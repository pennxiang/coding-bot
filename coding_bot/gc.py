"""Lifecycle garbage collection bounded by Issue/PR close state and TTL."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from coding_bot.config import AppConfig, RepoConfig
from coding_bot.git_ops import GitWorkspaceManager
from coding_bot.models import TaskRecord
from coding_bot.providers.base import ForgeProvider, ProviderError
from coding_bot.store import StateStore

logger = logging.getLogger("coding_bot.gc")


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    norm = ts.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


class LifecycleCleaner:
    """Reclaims orphan worktrees, closed-Issue/PR CLI sessions, logs, and temp git refs."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: StateStore,
        git_mgr: GitWorkspaceManager,
        providers: dict[str, ForgeProvider],
        claude_projects_dir: Path | None = None,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.config = config
        self.store = store
        self.git_mgr = git_mgr
        self.providers = providers
        self.claude_projects_dir = (
            Path(claude_projects_dir).expanduser()
            if claude_projects_dir is not None
            else Path("~/.claude/projects").expanduser()
        )
        self._run_cmd = run_cmd
        self._repos_by_key: dict[str, RepoConfig] = {r.repo_key: r for r in config.repos}

    def cleanup_startup_orphans(self) -> int:
        """Remove orphan worktrees and incomplete `.tmp` mirror dirs left by crashes."""
        removed = 0
        wt_dir = self.git_mgr.worktrees_dir
        if wt_dir.is_dir():
            for child in list(wt_dir.iterdir()):
                shutil.rmtree(child, ignore_errors=True)
                removed += 1

        repos_dir = self.git_mgr.repos_dir
        if repos_dir.is_dir():
            for child in list(repos_dir.iterdir()):
                if child.name.endswith(".tmp"):
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1

        for r in self.config.repos:
            if r.local_path is not None and r.local_path.is_dir():
                self.git_mgr.prune_worktrees(r.local_path)
            else:
                mirror = self.git_mgr.mirror_path(r.repo_key)
                if mirror.is_dir():
                    self.git_mgr.prune_worktrees(mirror)

        if removed:
            logger.info("Cleaned %d orphan worktree/tmp artifact(s) on startup", removed)
        return removed

    def _cleanup_cli_session(self, backend: str, session_id: str) -> bool:
        mode = self.config.general.session_cleanup
        if mode == "keep" or not session_id:
            return False

        agent_cfg = self.config.agents.get(backend.lower())
        eff_type = agent_cfg.effective_type if agent_cfg is not None else backend.lower()

        if eff_type == "agy":
            agy_bin = agent_cfg.bin if (agent_cfg and agent_cfg.bin) else "agy"
            subcmd = "clean" if mode == "delete" else "compact"
            try:
                proc = self._run_cmd(
                    [agy_bin, "conversations", subcmd, session_id, "--yes"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                return proc.returncode == 0
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("Failed to %s agy session %s: %s", subcmd, session_id, exc)
                return False

        if eff_type == "claude" and mode == "delete":
            if not self.claude_projects_dir.is_dir():
                return False
            deleted = False
            target_name = f"{session_id}.jsonl"
            for candidate in self.claude_projects_dir.rglob(target_name):
                if candidate.is_file():
                    with contextlib.suppress(OSError):
                        candidate.unlink()
                        deleted = True
            return deleted

        if mode == "delete" and (
            (agent_cfg is not None and agent_cfg.is_api_backend)
            or eff_type in ("openai_api", "anthropic_api")
            or session_id.startswith("api-")
        ):
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)
            candidate = self.config.general.work_root / "api-sessions" / f"{safe}.json"
            if candidate.is_file():
                with contextlib.suppress(OSError):
                    candidate.unlink()
                    return True
            return False

        return False

    def _delete_task_logs(self, job_id: str) -> int:
        logs_dir = self.config.general.work_root / "logs"
        if not logs_dir.is_dir():
            return 0
        count = 0
        for pattern in (f"{job_id}.*", f"{job_id}-*"):
            for path in logs_dir.glob(pattern):
                if path.is_file():
                    with contextlib.suppress(OSError):
                        path.unlink()
                        count += 1
        return count

    def _delete_attach_worktree(self, repo_cfg: RepoConfig, issue_number: int) -> None:
        short = re.sub(r"[^A-Za-z0-9._-]+", "-", repo_cfg.slug.rsplit("/", 1)[-1]).strip("-")
        wt_path = self.config.general.work_root / "attach-worktrees" / f"{short}-pr-{issue_number}"
        if wt_path.is_dir():
            shutil.rmtree(wt_path, ignore_errors=True)
            if repo_cfg.local_path is not None and repo_cfg.local_path.is_dir():
                self.git_mgr.prune_worktrees(repo_cfg.local_path)

    def _delete_pr_ref(self, repo_cfg: RepoConfig, issue_number: int) -> None:
        if repo_cfg.local_path is not None:
            self.git_mgr.delete_ref(
                repo_cfg.local_path, f"refs/remotes/coding-bot/pr/{issue_number}"
            )
        else:
            mirror = self.git_mgr.mirror_path(repo_cfg.repo_key)
            self.git_mgr.delete_ref(mirror, f"refs/remotes/origin/pr/{issue_number}")

    def _sweep_expired_logs(self, retention_days: int) -> int:
        logs_dir = self.config.general.work_root / "logs"
        if not logs_dir.is_dir():
            return 0
        cutoff = time.time() - (retention_days * 86400)
        removed = 0
        for path in logs_dir.iterdir():
            if not path.is_file() or path.name.startswith("launchd-"):
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def run_gc_pass(self) -> dict[str, int]:
        """Run one lifecycle GC pass for closed Issues/PRs and TTL-expired artifacts."""
        stats = {
            "issues_checked": 0,
            "tasks_cleaned": 0,
            "sessions_cleaned": 0,
            "logs_deleted": 0,
        }
        now = datetime.now(timezone.utc)
        ttl_cutoff = now - timedelta(days=self.config.general.log_retention_days)

        tasks = self.store.get_uncleaned_tasks()
        active_issues: set[tuple[str, int]] = set()
        grouped: dict[tuple[str, int], list[TaskRecord]] = {}
        for t in tasks:
            key = (t.repo_key, t.issue_number)
            if t.status in ("queued", "running"):
                active_issues.add(key)
            else:
                grouped.setdefault(key, []).append(t)

        for (repo_key, issue_number), issue_tasks in grouped.items():
            if (repo_key, issue_number) in active_issues:
                continue
            repo_cfg = self._repos_by_key.get(repo_key)
            if repo_cfg is None:
                continue
            provider = self.providers.get(repo_cfg.provider)
            if provider is None:
                continue

            is_closed = False
            try:
                issue = provider.get_issue_or_pr(repo_cfg.slug, issue_number)
                stats["issues_checked"] += 1
                is_closed = issue.state.strip().lower() != "open"
            except ProviderError as exc:
                logger.warning(
                    "GC skipped remote state check for %s #%d: %s", repo_key, issue_number, exc
                )

            cleaned_any_for_closed = False
            for task in issue_tasks:
                created_dt = _parse_iso(task.created_at)
                is_expired = created_dt is not None and created_dt < ttl_cutoff
                if not is_closed and not is_expired:
                    continue

                if task.session_id:
                    for sid in [s.strip() for s in task.session_id.split(",") if s.strip()]:
                        if self._cleanup_cli_session(task.backend, sid):
                            stats["sessions_cleaned"] += 1

                stats["logs_deleted"] += self._delete_task_logs(task.job_id)
                self.store.mark_task_cleaned(task.job_id)
                stats["tasks_cleaned"] += 1
                if is_closed:
                    cleaned_any_for_closed = True

            if cleaned_any_for_closed:
                self._delete_pr_ref(repo_cfg, issue_number)
                self._delete_attach_worktree(repo_cfg, issue_number)

        stats["logs_deleted"] += self._sweep_expired_logs(self.config.general.log_retention_days)
        self.store.checkpoint_wal()
        return stats
