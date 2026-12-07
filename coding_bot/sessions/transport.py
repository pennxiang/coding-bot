"""Transport abstraction for syncing and querying the central session ledger."""

from __future__ import annotations

import json
import shlex
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from coding_bot.sessions.ledger import SessionLedger
from coding_bot.sessions.models import HookConfig, PushRecord, TrackedBranch
from coding_bot.store import StateStore


class TransportError(RuntimeError):
    """Raised when the central ledger transport is unreachable or returns an error."""


class SessionTransport(ABC):
    """Protocol-agnostic interface to reach the central `coding-bot` session ledger."""

    @abstractmethod
    def ping(self) -> tuple[bool, str]:
        """Verify connectivity to the central ledger; returns `(ok, detail)`."""

    @abstractmethod
    def ingest_batch(self, records: list[PushRecord]) -> int:
        """Idempotently upsert `records` into the central ledger; returns ingested count."""

    @abstractmethod
    def query_branches(
        self,
        *,
        target: str = "",
        repo_slug: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
    ) -> list[TrackedBranch]:
        """Query tracked branches/PRs from the central ledger."""

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query notified inbox events incrementally by rowid cursor (oldest-first)."""
        return []


class LocalSqliteTransport(SessionTransport):
    """Direct local SQLite access when `coding-bot` runs on the same machine."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser()

    def ping(self) -> tuple[bool, str]:
        try:
            ledger = SessionLedger(self.db_path)
            try:
                return True, f"local sqlite ok ({self.db_path})"
            finally:
                ledger.close()
        except Exception as exc:
            return False, str(exc)

    def ingest_batch(self, records: list[PushRecord]) -> int:
        if not records:
            return 0
        ledger = SessionLedger(self.db_path)
        try:
            for rec in records:
                ledger.record_push(rec, mark_synced=True, is_sync_replay=True)
            return len(records)
        finally:
            ledger.close()

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        store = StateStore(self.db_path)
        try:
            return store.list_inbox_events_since(
                since_id=since_id,
                repo_slug=repo_slug,
                limit=limit,
                only_notified=True,
            )
        finally:
            store.close()

    def query_branches(
        self,
        *,
        target: str = "",
        repo_slug: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
    ) -> list[TrackedBranch]:
        ledger = SessionLedger(self.db_path)
        try:
            if target:
                found = ledger.find_branch(target)
                return [found] if found is not None else []
            return ledger.list_branches(
                repo_slug=repo_slug,
                host_id=host_id,
                pr_only=pr_only,
                open_only=open_only,
                limit=limit,
            )
        finally:
            ledger.close()

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        store = StateStore(self.db_path)
        try:
            return store.list_inbox_events_since(
                since_id=since_id,
                repo_slug=repo_slug,
                limit=limit,
                only_notified=True,
            )
        finally:
            store.close()


class SshTransport(SessionTransport):
    """Zero-open-port SSH transport invoking `coding-bot session ...` on the central host."""

    def __init__(
        self,
        bot_ssh_target: str,
        *,
        bot_cli_cmd: str = "python3 -m coding_bot",
        central_db_path: str = "~/.coding-bot/state.db",
        timeout_sec: int = 5,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.bot_ssh_target = bot_ssh_target.strip()
        self.bot_cli_cmd = bot_cli_cmd.strip() or "python3 -m coding_bot"
        self.central_db_path = central_db_path
        self.timeout_sec = max(2, timeout_sec)
        self._run_cmd = run_cmd

    def _ssh_exec(
        self,
        remote_args: list[str],
        *,
        stdin_text: str | None = None,
        timeout_sec: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if not self.bot_ssh_target:
            raise TransportError("bot_ssh_target is empty")
        remote_cmd = f"{self.bot_cli_cmd} " + " ".join(shlex.quote(a) for a in remote_args)
        argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={timeout_sec or self.timeout_sec}",
            self.bot_ssh_target,
            remote_cmd,
        ]
        try:
            return self._run_cmd(
                argv,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=(timeout_sec or self.timeout_sec) + 5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise TransportError(f"SSH transport to '{self.bot_ssh_target}' failed: {exc}") from exc

    def ping(self) -> tuple[bool, str]:
        try:
            proc = self._ssh_exec(["session", "ping", "--db", self.central_db_path])
        except TransportError as exc:
            return False, str(exc)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            return False, detail
        return True, (proc.stdout.strip() or "ok")

    def ingest_batch(self, records: list[PushRecord]) -> int:
        if not records:
            return 0
        payload = json.dumps([r.to_dict() for r in records], ensure_ascii=False)
        proc = self._ssh_exec(
            ["session", "ingest", "--db", self.central_db_path],
            stdin_text=payload,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            raise TransportError(f"Remote ingest failed: {detail}")
        try:
            data = json.loads(proc.stdout.strip() or "{}")
            return int(data.get("ingested", len(records)))
        except (ValueError, TypeError):
            return len(records)

    def query_branches(
        self,
        *,
        target: str = "",
        repo_slug: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
    ) -> list[TrackedBranch]:
        args = ["session", "query-json", "--db", self.central_db_path, "--limit", str(limit)]
        if target:
            args.extend(["--target", target])
        if repo_slug:
            args.extend(["--repo", repo_slug])
        if host_id:
            args.extend(["--host", host_id])
        if pr_only:
            args.append("--prs")
        if open_only:
            args.append("--open")
        proc = self._ssh_exec(args, timeout_sec=max(self.timeout_sec, 8))
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            raise TransportError(f"Remote query failed: {detail}")
        try:
            raw = json.loads(proc.stdout.strip() or "[]")
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid JSON from central ledger: {exc}") from exc
        if not isinstance(raw, list):
            return []
        return [TrackedBranch.from_dict(item) for item in raw if isinstance(item, dict)]

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        args = [
            "session",
            "inbox-json",
            "--db",
            self.central_db_path,
            "--since-id",
            str(max(0, int(since_id))),
            "--limit",
            str(max(1, int(limit))),
        ]
        if repo_slug:
            args.extend(["--repo", repo_slug])
        proc = self._ssh_exec(args, timeout_sec=max(self.timeout_sec, 8))
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            raise TransportError(f"Remote inbox query failed: {detail}")
        try:
            raw = json.loads(proc.stdout.strip() or "[]")
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid inbox JSON from central ledger: {exc}") from exc
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]


def build_transport(hook_cfg: HookConfig) -> SessionTransport:
    """Instantiate the configured SessionTransport for a HookConfig."""
    if hook_cfg.is_local_central:
        return LocalSqliteTransport(hook_cfg.central_db_path)
    return SshTransport(
        hook_cfg.bot_ssh_target,
        bot_cli_cmd=hook_cfg.bot_cli_cmd,
        central_db_path=str(hook_cfg.central_db_path),
        timeout_sec=hook_cfg.timeout_sec,
    )
