"""Local-First session persistence, idempotent sync replay, and resilient ledger queries."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from coding_bot.sessions.ledger import SessionLedger
from coding_bot.sessions.models import HookConfig, PushRecord, TrackedBranch
from coding_bot.sessions.transport import SessionTransport, TransportError, build_transport

logger = logging.getLogger("coding_bot.sessions.sync")


class SessionSyncService:
    """Writes every push locally first (offline backup), then idempotently syncs to central."""

    def __init__(
        self,
        hook_cfg: HookConfig,
        *,
        transport: SessionTransport | None = None,
    ) -> None:
        self.hook_cfg = hook_cfg
        self.transport = transport or build_transport(hook_cfg)

    @property
    def backup_db_path(self) -> Path:
        if self.hook_cfg.is_local_central:
            return Path(self.hook_cfg.central_db_path).expanduser()
        return Path(self.hook_cfg.local_db_path).expanduser()

    def record_local_and_sync(self, record: PushRecord) -> tuple[bool, int]:
        """Persist `record` locally first; sync all pending local records to central if remote.

        Returns `(synced_now, total_synced_count)`. Never raises on remote network errors.
        """
        local_ledger = SessionLedger(self.backup_db_path)
        try:
            if self.hook_cfg.is_local_central:
                local_ledger.record_push(record, mark_synced=True)
                return True, 1

            # Edge machine: always persist locally first so offline backup never loses a push.
            local_ledger.record_push(record, mark_synced=False)
            synced = self._flush_unsynced_ledger(local_ledger)
            return synced > 0, synced
        finally:
            local_ledger.close()

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query incremental inbox events from the central ledger via configured transport."""
        return self.transport.query_inbox_events(
            since_id=since_id,
            repo_slug=repo_slug,
            limit=limit,
        )

    def sync_pending(self, *, limit: int = 100) -> int:
        """Replay all locally backed-up records with `synced_at IS NULL` to central."""
        if self.hook_cfg.is_local_central:
            return 0
        local_ledger = SessionLedger(self.backup_db_path)
        try:
            return self._flush_unsynced_ledger(local_ledger, limit=limit)
        finally:
            local_ledger.close()

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query incremental inbox events from the central ledger via configured transport."""
        return self.transport.query_inbox_events(
            since_id=since_id,
            repo_slug=repo_slug,
            limit=limit,
        )

    def _flush_unsynced_ledger(self, local_ledger: SessionLedger, *, limit: int = 100) -> int:
        pending = local_ledger.list_unsynced(limit=limit)
        if not pending:
            return 0
        row_ids = [rid for rid, _ in pending]
        records = [rec for _, rec in pending]
        try:
            ingested = self.transport.ingest_batch(records)
        except TransportError as exc:
            logger.debug("Deferred session sync (central unreachable): %s", exc)
            return 0
        if ingested > 0:
            local_ledger.mark_synced(row_ids)
        return len(row_ids)

    def query_branches(
        self,
        *,
        target: str = "",
        repo_slug: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
        allow_fallback: bool = True,
    ) -> tuple[list[TrackedBranch], bool]:
        """Query central ledger first; on outage fall back to local backup database.

        Returns `(branches, used_local_fallback)`.
        """
        if not self.hook_cfg.is_local_central:
            # Opportunistically flush any pending records before querying.
            try:
                self.sync_pending(limit=50)
            except Exception:
                pass
        try:
            items = self.transport.query_branches(
                target=target,
                repo_slug=repo_slug,
                host_id=host_id,
                pr_only=pr_only,
                open_only=open_only,
                limit=limit,
            )
            return items, False
        except TransportError:
            if not allow_fallback or self.hook_cfg.is_local_central:
                raise

        local_ledger = SessionLedger(self.backup_db_path)
        try:
            if target:
                found = local_ledger.find_branch(target)
                return ([found] if found is not None else []), True
            return (
                local_ledger.list_branches(
                    repo_slug=repo_slug,
                    host_id=host_id,
                    pr_only=pr_only,
                    open_only=open_only,
                    limit=limit,
                ),
                True,
            )
        finally:
            local_ledger.close()

    def query_inbox_events(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query incremental inbox events from the central ledger via configured transport."""
        return self.transport.query_inbox_events(
            since_id=since_id,
            repo_slug=repo_slug,
            limit=limit,
        )
