"""Pure data models for PR/branch-to-session tracking and cross-machine resume."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HookConfig:
    """Per-machine Git hook and ledger sync configuration (`~/.coding-bot/hook.toml`)."""

    host_id: str
    ssh_target: str = ""
    report_mode: str = "local"  # "local" | "ssh"
    local_db_path: Path = Path("~/.coding-bot/local-sessions.db")
    central_db_path: Path = Path("~/.coding-bot/state.db")
    bot_ssh_target: str = ""
    bot_cli_cmd: str = "python3 -m coding_bot"
    default_client: str = ""
    timeout_sec: int = 5

    @property
    def is_local_central(self) -> bool:
        return self.report_mode.strip().lower() == "local"


@dataclass(frozen=True)
class DetectedSession:
    """Session identity detected by a SessionAdapter during `git pre-push`."""

    client_id: str
    session_id: str = ""
    session_name: str = ""
    resumable: bool = False
    cwd: str = ""


@dataclass(frozen=True)
class PushRecord:
    """Normalized push event recorded locally and synced to the central ledger."""

    repo_slug: str
    branch: str
    head_sha: str
    host_id: str
    ssh_target: str = ""
    client_id: str = "manual"
    session_id: str = ""
    session_name: str = ""
    cwd: str = ""
    resumable: bool = False
    pushed_at: str = ""
    remote_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_slug": self.repo_slug,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "host_id": self.host_id,
            "ssh_target": self.ssh_target,
            "client_id": self.client_id,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "cwd": self.cwd,
            "resumable": self.resumable,
            "pushed_at": self.pushed_at,
            "remote_url": self.remote_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PushRecord":
        return cls(
            repo_slug=str(data.get("repo_slug") or "").strip(),
            branch=str(data.get("branch") or "").strip(),
            head_sha=str(data.get("head_sha") or "").strip(),
            host_id=str(data.get("host_id") or "").strip(),
            ssh_target=str(data.get("ssh_target") or "").strip(),
            client_id=str(data.get("client_id") or "manual").strip(),
            session_id=str(data.get("session_id") or "").strip(),
            session_name=str(data.get("session_name") or "").strip(),
            cwd=str(data.get("cwd") or "").strip(),
            resumable=bool(data.get("resumable", False)),
            pushed_at=str(data.get("pushed_at") or "").strip(),
            remote_url=str(data.get("remote_url") or "").strip(),
        )


@dataclass(frozen=True)
class BranchSession:
    """One (host, client, session) contribution bound to a TrackedBranch."""

    id: int
    branch_record_id: int
    host_id: str
    ssh_target: str
    client_id: str
    session_id: str
    session_name: str
    cwd: str
    resumable: bool
    last_head_sha: str
    push_count: int
    created_at: str
    updated_at: str
    synced_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "branch_record_id": self.branch_record_id,
            "host_id": self.host_id,
            "ssh_target": self.ssh_target,
            "client_id": self.client_id,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "cwd": self.cwd,
            "resumable": self.resumable,
            "last_head_sha": self.last_head_sha,
            "push_count": self.push_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "synced_at": self.synced_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BranchSession":
        return cls(
            id=int(data.get("id") or 0),
            branch_record_id=int(data.get("branch_record_id") or 0),
            host_id=str(data.get("host_id") or ""),
            ssh_target=str(data.get("ssh_target") or ""),
            client_id=str(data.get("client_id") or "manual"),
            session_id=str(data.get("session_id") or ""),
            session_name=str(data.get("session_name") or ""),
            cwd=str(data.get("cwd") or ""),
            resumable=bool(data.get("resumable", False)),
            last_head_sha=str(data.get("last_head_sha") or ""),
            push_count=int(data.get("push_count") or 1),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            synced_at=data.get("synced_at"),
        )


@dataclass(frozen=True)
class TrackedBranch:
    """Unique ledger entry per (repo_slug, branch) / (repo_slug, pr_number) with 1:N sessions."""

    id: int
    repo_slug: str
    branch: str
    pr_number: int | None
    pr_title: str
    pr_url: str
    pr_state: str
    remote_url: str
    created_at: str
    updated_at: str
    sessions: tuple[BranchSession, ...] = field(default_factory=tuple)

    @property
    def latest_session(self) -> BranchSession | None:
        if not self.sessions:
            return None
        return self.sessions[0]

    @property
    def short_repo(self) -> str:
        return self.repo_slug.rsplit("/", 1)[-1]

    @property
    def display_ref(self) -> str:
        if self.pr_number is not None:
            return f"{self.short_repo}#{self.pr_number}"
        return f"{self.short_repo}:{self.branch}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo_slug": self.repo_slug,
            "branch": self.branch,
            "pr_number": self.pr_number,
            "pr_title": self.pr_title,
            "pr_url": self.pr_url,
            "pr_state": self.pr_state,
            "remote_url": self.remote_url,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "sessions": [s.to_dict() for s in self.sessions],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrackedBranch":
        raw_pr = data.get("pr_number")
        pr_num = int(raw_pr) if raw_pr is not None else None
        raw_sessions = data.get("sessions") or []
        sessions = tuple(
            BranchSession.from_dict(s) for s in raw_sessions if isinstance(s, dict)
        )
        return cls(
            id=int(data.get("id") or 0),
            repo_slug=str(data.get("repo_slug") or ""),
            branch=str(data.get("branch") or ""),
            pr_number=pr_num,
            pr_title=str(data.get("pr_title") or ""),
            pr_url=str(data.get("pr_url") or ""),
            pr_state=str(data.get("pr_state") or ""),
            remote_url=str(data.get("remote_url") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            sessions=sessions,
        )


@dataclass(frozen=True)
class PreparedWorktree:
    """Resolved working directory where a resumed session should run safely."""

    target_cwd: Path
    is_isolated_worktree: bool
    branch: str
    note: str = ""
