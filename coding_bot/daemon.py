"""24/7 polling daemon with per-issue concurrency, streaming progress, patch guard, resume, and GC."""

from __future__ import annotations

import json
import logging
import os
import random
import subprocess
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from coding_bot.board import BoardService, format_board_text
from coding_bot.channels import (
    InboundMessage,
    MessageChannel,
    compose_channel_notifier,
    create_channels,
)
from coding_bot.config import AppConfig, ProviderConfig, RepoConfig, resolve_token
from coding_bot.formatter import (
    extract_json_block,
    render_placeholder,
    render_review_comment,
    render_standard_comment,
    validate_pr_body_against_template,
)
from coding_bot.gc import LifecycleCleaner
from coding_bot.git_ops import GitWorkspaceManager, is_protected_branch
from coding_bot.inbox import InboxWatcher, format_inbox_history_text
from coding_bot.models import AgentResult, Comment, IssueOrPR, ParsedCommand, RepoContext, TaskRecord
from coding_bot.notifier import (
    Notifier,
    ProgressSnapshot,
)
from coding_bot.parser import CommandParseError, is_bot_reply, parse_comment
from coding_bot.prompts import (
    DEEP_LENS_GROUPS,
    build_mode_prompt,
    build_review_prompt,
    build_verifier_prompt,
)
from coding_bot.providers import create_provider
from coding_bot.providers.base import ForgeProvider
from coding_bot.sessions import SessionLedger, format_sessions_text
from coding_bot.quota import (
    QuotaReport,
    fetch_agy_usage,
    find_low_quota_buckets,
    format_quota_markdown,
)
from coding_bot.repo_context import load_repo_context
from coding_bot.runners import create_runner
from coding_bot.runners.base import AgentRunner, classify_cli_error
from coding_bot.store import StateStore, utc_now_iso
from coding_bot.weixin import WeixinMessage
from coding_bot.workspace import WorkspaceRepo, discover_workspace_repos, format_workspace_catalog

logger = logging.getLogger("coding_bot.daemon")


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


@dataclass
class _BackendCooldownState:
    paused_until: float = 0.0
    consecutive_429: int = 0
    last_429_at: float = 0.0
    probe_needed: bool = False
    probe_in_flight: bool = False


class BackendRateLimitGovernor:
    """Process-wide per-backend 429 cooldown with single-probe recovery.

    Prevents concurrent jobs from hammering an already rate-limited account and
    deduplicates simultaneous 429 bursts within a short window.
    """

    def __init__(
        self,
        *,
        base_cooldown_sec: float = 30.0,
        max_cooldown_sec: float = 120.0,
        burst_dedupe_sec: float = 5.0,
    ) -> None:
        self.base_cooldown_sec = base_cooldown_sec
        self.max_cooldown_sec = max_cooldown_sec
        self.burst_dedupe_sec = burst_dedupe_sec
        self._cond = threading.Condition()
        self._states: dict[str, _BackendCooldownState] = {}

    def _get(self, backend: str) -> _BackendCooldownState:
        st = self._states.get(backend)
        if st is None:
            st = _BackendCooldownState()
            self._states[backend] = st
        return st

    def wait_for_admission(
        self,
        backend: str,
        *,
        cancel_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[bool, bool]:
        """Wait until cooldown expires and (if probing) acquire the single probe slot.

        Returns ``(admitted, is_probe)``; ``admitted`` is False only if cancelled/stopped.
        """
        with self._cond:
            while True:
                if (cancel_event is not None and cancel_event.is_set()) or (
                    stop_event is not None and stop_event.is_set()
                ):
                    return False, False
                st = self._get(backend)
                now = time.monotonic()
                if now < st.paused_until:
                    wait_s = min(st.paused_until - now, 0.5)
                    self._cond.wait(timeout=wait_s)
                    continue
                if st.probe_needed:
                    if st.probe_in_flight:
                        self._cond.wait(timeout=0.5)
                        continue
                    st.probe_in_flight = True
                    return True, True
                return True, False

    def on_success(self, backend: str) -> None:
        with self._cond:
            st = self._get(backend)
            st.consecutive_429 = 0
            st.paused_until = 0.0
            st.probe_needed = False
            st.probe_in_flight = False
            self._cond.notify_all()

    def on_rate_limit(self, backend: str, retry_after_sec: float | None = None) -> float:
        """Record a 429/rate-limit hit and return the computed cooldown duration (seconds)."""
        with self._cond:
            st = self._get(backend)
            now = time.monotonic()
            if (now - st.last_429_at) >= self.burst_dedupe_sec or st.consecutive_429 == 0:
                st.consecutive_429 += 1
            st.last_429_at = now
            exp_wait = min(
                self.base_cooldown_sec * (2 ** max(0, st.consecutive_429 - 1)),
                self.max_cooldown_sec,
            )
            jitter = exp_wait * random.uniform(-0.15, 0.15)
            cooldown = max(retry_after_sec or 0.0, max(1.0, exp_wait + jitter))
            if self.base_cooldown_sec < 1.0:
                cooldown = max(retry_after_sec or 0.0, exp_wait)
            st.paused_until = max(st.paused_until, now + cooldown)
            st.probe_needed = True
            st.probe_in_flight = False
            self._cond.notify_all()
            return cooldown

    def release_probe(self, backend: str) -> None:
        with self._cond:
            st = self._get(backend)
            if st.probe_in_flight:
                st.probe_in_flight = False
                self._cond.notify_all()


@dataclass
class _QueuedJob:
    job_id: str
    repo_cfg: RepoConfig
    provider_cfg: ProviderConfig
    provider: ForgeProvider
    token: str
    comment: Comment
    cmd: ParsedCommand
    reply_comment_id: str
    cancel_event: threading.Event
    effective_mode: str
    resume_session_id: str = ""


class CodingBotDaemon:
    """Orchestrates polling, per-issue concurrency, streaming execution, notifications, quota, and GC."""

    def __init__(
        self,
        config: AppConfig,
        *,
        store: StateStore | None = None,
        git_mgr: GitWorkspaceManager | None = None,
        provider_factory: Callable[[ProviderConfig, str], ForgeProvider] = create_provider,
        runner_factory: Callable[[str, Any, Path], AgentRunner] = create_runner,
        token_resolver: Callable[[ProviderConfig], str] = resolve_token,
        notifier: Notifier | None = None,
        channels: list[MessageChannel] | None = None,
        quota_fetcher: Callable[[str], QuotaReport] | None = None,
        start_workers: bool = True,
        rate_limit_governor: BackendRateLimitGovernor | None = None,
        transient_retry_base_sec: float = 10.0,
    ) -> None:
        self.config = config
        self.config.general.work_root.mkdir(parents=True, exist_ok=True)
        self.store = store or StateStore(self.config.general.work_root / "state.db")
        self.git_mgr = git_mgr or GitWorkspaceManager(
            self.config.general.work_root,
            clone_timeout_sec=self.config.general.git_clone_timeout_sec,
        )
        self._provider_factory = provider_factory
        self._runner_factory = runner_factory
        self._token_resolver = token_resolver
        self.channels: list[MessageChannel] = (
            list(channels) if channels is not None else create_channels(self.config)
        )
        self._channels_by_name: dict[str, MessageChannel] = {
            ch.name: ch for ch in self.channels if ch.name
        }
        self.notifier = compose_channel_notifier(self.channels, extra_notifier=notifier)
        self._quota_fetcher = quota_fetcher or (lambda agy_bin: fetch_agy_usage(agy_bin))

        self._stop_event = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._active_lock = threading.Lock()
        self._active_cancels: dict[tuple[str, int], list[threading.Event]] = {}
        self._tokens: dict[str, str] = {}
        self._providers: dict[str, ForgeProvider] = {}
        self._runners: dict[str, AgentRunner] = {}
        self._last_polled: dict[str, float] = {}
        self._last_gc: float = 0.0
        self._last_quota_check: float = 0.0
        self._last_inbox_poll: float = 0.0
        self._warned_quota_keys: set[tuple[str, str]] = set()
        self.rate_governor = rate_limit_governor or BackendRateLimitGovernor()
        self._transient_retry_base_sec = transient_retry_base_sec

        # Dual concurrency ceilings + per-issue serialization + brief per-repo git metadata lock.
        max_jobs = max(1, self.config.general.max_concurrent_jobs)
        max_write = max(1, min(self.config.general.max_concurrent_write_jobs, max_jobs))
        self._global_sem = threading.BoundedSemaphore(max_jobs)
        self._write_sem = threading.BoundedSemaphore(max_write)
        self._locks_guard = threading.Lock()
        self._issue_locks: dict[tuple[str, int], threading.Lock] = {}
        self._repo_git_locks: dict[str, threading.Lock] = {}
        self._weixin_chat_locks: dict[str, threading.Lock] = {}
        self._futures_lock = threading.Lock()
        self._pending_futures: set[Future[None]] = set()
        self._start_workers = start_workers
        # Allow slightly more dispatcher threads than max_jobs so queued issues wait on locks cleanly.
        self._executor = (
            ThreadPoolExecutor(max_workers=max(max_jobs * 2, 4), thread_name_prefix="job")
            if start_workers
            else None
        )

        for pname, pcfg in self.config.providers.items():
            tok = self._token_resolver(pcfg)
            self._tokens[pname] = tok
            self._providers[pname] = self._provider_factory(pcfg, tok)

        for aname, acfg in self.config.agents.items():
            self._runners[aname] = self._runner_factory(
                aname, acfg, self.config.general.work_root
            )

        self.cleaner = LifecycleCleaner(
            config=self.config,
            store=self.store,
            git_mgr=self.git_mgr,
            providers=self._providers,
        )
        self.board = BoardService(
            config=self.config,
            store=self.store,
            providers=self._providers,
            cache_ttl_sec=30.0,
        )

        self.session_ledger = SessionLedger(self.store.db_path)

        self.inbox_watcher: InboxWatcher | None = None
        if self.config.inbox is not None and self.config.inbox.enabled:
            self.inbox_watcher = InboxWatcher(
                config=self.config,
                store=self.store,
                providers=self._providers,
                notifier=self.notifier,
                session_ledger=self.session_ledger,
            )

    def _get_issue_lock(self, repo_key: str, issue_num: int) -> threading.Lock:
        key = (repo_key, issue_num)
        with self._locks_guard:
            lock = self._issue_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._issue_locks[key] = lock
            return lock

    def _get_repo_git_lock(self, repo_key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._repo_git_locks.get(repo_key)
            if lock is None:
                lock = threading.Lock()
                self._repo_git_locks[repo_key] = lock
            return lock

    def _get_weixin_chat_lock(self, user_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._weixin_chat_locks.get(user_id)
            if lock is None:
                lock = threading.Lock()
                self._weixin_chat_locks[user_id] = lock
            return lock

    def _register_cancel(self, repo_key: str, issue_num: int, ev: threading.Event) -> None:
        with self._active_lock:
            self._active_cancels.setdefault((repo_key, issue_num), []).append(ev)

    def _unregister_cancel(self, repo_key: str, issue_num: int, ev: threading.Event) -> None:
        with self._active_lock:
            lst = self._active_cancels.get((repo_key, issue_num))
            if lst and ev in lst:
                lst.remove(ev)
                if not lst:
                    self._active_cancels.pop((repo_key, issue_num), None)

    def _cancel_issue_jobs(self, repo_key: str, issue_num: int) -> int:
        with self._active_lock:
            events = list(self._active_cancels.get((repo_key, issue_num), []))
        for ev in events:
            ev.set()
        return len(events)

    def run_gc_once(self) -> dict[str, int]:
        """Run one lifecycle garbage-collection pass immediately."""
        return self.cleaner.run_gc_pass()

    def check_quota_and_notify(self) -> QuotaReport:
        """Fetch live `agy usage` and fire deduplicated out-of-band warning if low."""
        agy_cfg = self.config.agents.get("agy")
        agy_bin = agy_cfg.bin if agy_cfg else "agy"
        report = self._quota_fetcher(agy_bin)
        low = find_low_quota_buckets(report, self.config.general.quota_warn_threshold_pct)
        fresh_low = []
        for b in low:
            key = (b.bucket_id or f"{b.group}:{b.window}", b.reset_time)
            if key not in self._warned_quota_keys:
                self._warned_quota_keys.add(key)
                fresh_low.append(b)
        if fresh_low:
            lines = [
                f"- {b.group} ({b.window}): 剩余 {b.remaining_pct:.1f}% (重置: {b.reset_time or '-'})"
                for b in fresh_low
            ]
            self.notifier.on_quota_warning("\n".join(lines))
        return report

    def _check_daily_budget(self) -> str | None:
        max_jobs = self.config.general.max_daily_jobs
        max_tokens = self.config.general.max_daily_tokens
        if max_jobs <= 0 and max_tokens <= 0:
            return None
        daily = self.store.get_daily_usage()
        if max_jobs > 0 and daily["jobs"] >= max_jobs:
            return f"已达到今日任务上限（`{daily['jobs']}/{max_jobs}`），已触发每日配额熔断。"
        if max_tokens > 0 and daily["total_tokens"] >= max_tokens:
            return (
                f"已达到今日 Token 上限（`{daily['total_tokens']:,}/{max_tokens:,}`），"
                "已触发每日配额熔断。"
            )
        return None

    def _resolve_resume_target(
        self, repo_key: str, issue_number: int, resume_job_id: str
    ) -> tuple[TaskRecord | None, str]:
        """Find the previous TaskRecord and session_id to resume."""
        target: TaskRecord | None = None
        if resume_job_id:
            target = self.store.get_task(resume_job_id)
            if target is None:
                return None, f"未找到历史任务 `{resume_job_id}`，无法续跑。"
        else:
            recent = self.store.get_recent_tasks(repo_key, limit=20)
            for t in recent:
                if t.issue_number == issue_number and t.session_id:
                    target = t
                    break
            if target is None:
                return None, f"#{issue_number} 下没有可续跑的历史会话记录。"

        if not target.session_id:
            return None, f"历史任务 `{target.job_id}` 没有记录 CLI `session_id`，无法续跑。"
        last_sid = [s.strip() for s in target.session_id.split(",") if s.strip()][-1]
        return target, last_sid

    def poll_once(self) -> int:
        """Poll all configured repositories once; return number of AI jobs enqueued."""
        enqueued = 0
        for repo_cfg in self.config.repos:
            try:
                enqueued += self._poll_repo(repo_cfg)
            except Exception as exc:  # pragma: no cover - defensive loop guard
                logger.exception("Polling %s failed: %s", repo_cfg.repo_key, exc)
        return enqueued

    def _poll_repo(self, repo_cfg: RepoConfig) -> int:
        repo_key = repo_cfg.repo_key
        cursor = self.store.get_cursor(repo_key)
        if cursor is None:
            now_iso = utc_now_iso()
            self.store.set_cursor(repo_key, now_iso)
            logger.info("Initialized cold-start cursor for %s at %s", repo_key, now_iso)
            return 0

        provider_cfg = self.config.providers[repo_cfg.provider]
        provider = self._providers[repo_cfg.provider]
        comments = provider.list_recent_comments(repo_cfg.slug, cursor, limit=50)
        logger.debug("Polled %s since %s: fetched %d comment(s)", repo_key, cursor, len(comments))
        if not comments:
            return 0

        enqueued = 0
        cursor_dt = _parse_iso(cursor)
        max_ts_dt = cursor_dt
        for comment in comments:
            for raw_ts in (comment.created_at, comment.updated_at):
                parsed_ts = _parse_iso(raw_ts)
                if parsed_ts is not None and (max_ts_dt is None or parsed_ts > max_ts_dt):
                    max_ts_dt = parsed_ts

            if self.store.is_comment_processed(repo_key, comment.id):
                continue

            if comment.author not in provider_cfg.allowed_users:
                if self.inbox_watcher is not None:
                    try:
                        self.inbox_watcher.handle_comment(repo_cfg, provider_cfg, provider, comment)
                    except Exception as exc:
                        logger.warning(
                            "Inbox comment handling failed for %s #%d comment=%s: %s",
                            repo_key,
                            comment.issue_number,
                            comment.id,
                            exc,
                        )
                self.store.mark_comment_processed(repo_key, comment.id)
                continue

            if is_bot_reply(comment.body, self.config.general.reply_marker):
                self.store.mark_comment_processed(repo_key, comment.id)
                continue

            try:
                cmd = parse_comment(comment, self.config, repo_cfg, provider_cfg)
            except CommandParseError as exc:
                self.store.mark_comment_processed(repo_key, comment.id)
                err_body = render_standard_comment(
                    marker=self.config.general.reply_marker,
                    title="❌ 指令解析失败",
                    body=str(exc),
                )
                provider.post_comment(repo_cfg.slug, comment.issue_number, err_body)
                continue

            if cmd is None:
                self.store.mark_comment_processed(repo_key, comment.id)
                continue

            self.store.mark_comment_processed(repo_key, comment.id)

            if cmd.is_control:
                self._handle_control_command(repo_cfg, provider, comment, cmd)
                continue

            budget_err = self._check_daily_budget()
            if budget_err:
                body = render_standard_comment(
                    marker=self.config.general.reply_marker,
                    title=f"⚠️ {self.config.general.bot_name} 配额熔断",
                    body=budget_err,
                )
                provider.post_comment(repo_cfg.slug, comment.issue_number, body)
                self.notifier.on_quota_warning(f"[{repo_cfg.slug} #{comment.issue_number}] {budget_err}")
                continue

            effective_mode = cmd.mode
            resume_session_id = ""
            if cmd.mode == "resume":
                prev_task, sid_or_err = self._resolve_resume_target(
                    repo_key, comment.issue_number, cmd.resume_job_id
                )
                if prev_task is None:
                    provider.post_comment(
                        repo_cfg.slug,
                        comment.issue_number,
                        render_standard_comment(
                            marker=self.config.general.reply_marker,
                            title=f"❌ {self.config.general.bot_name} 续跑失败",
                            body=sid_or_err,
                        ),
                    )
                    continue
                effective_mode = prev_task.mode
                resume_session_id = sid_or_err

            job_id = f"job-{uuid.uuid4().hex[:10]}"
            status_hint = (
                f"正在续跑会话 `{resume_session_id[:12]}...`..."
                if resume_session_id
                else "已加入队列，正在准备隔离工作区..."
            )
            placeholder = render_placeholder(
                self.config.general.reply_marker,
                cmd,
                status_hint,
                bot_name=self.config.general.bot_name,
            )
            reply_id = provider.post_comment(repo_cfg.slug, comment.issue_number, placeholder)
            self.store.create_task(
                TaskRecord(
                    job_id=job_id,
                    repo_key=repo_key,
                    issue_number=comment.issue_number,
                    comment_id=comment.id,
                    mode=effective_mode,
                    backend=cmd.backend,
                    model_id=cmd.model_id,
                    effort=cmd.effort,
                    status="queued",
                    reply_comment_id=reply_id,
                    session_id=resume_session_id or None,
                )
            )
            cancel_ev = threading.Event()
            self._register_cancel(repo_key, comment.issue_number, cancel_ev)
            queued = _QueuedJob(
                job_id=job_id,
                repo_cfg=repo_cfg,
                provider_cfg=provider_cfg,
                provider=provider,
                token=self._tokens[repo_cfg.provider],
                comment=comment,
                cmd=cmd,
                reply_comment_id=reply_id,
                cancel_event=cancel_ev,
                effective_mode=effective_mode,
                resume_session_id=resume_session_id,
            )
            self._submit_job(queued)
            logger.info(
                "Enqueued %s for %s #%d (comment=%s, mode=%s, backend=%s, model=%s)",
                job_id,
                repo_key,
                comment.issue_number,
                comment.id,
                effective_mode,
                cmd.backend,
                cmd.model_id,
            )
            enqueued += 1

        if max_ts_dt is not None and (cursor_dt is None or max_ts_dt > cursor_dt):
            shifted = (max_ts_dt - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.store.set_cursor(repo_key, shifted)
        return enqueued

    def _submit_job(self, job: _QueuedJob) -> None:
        if self._executor is None:
            self._run_job_wrapper(job)
            return
        fut = self._executor.submit(self._run_job_wrapper, job)
        with self._futures_lock:
            self._pending_futures.add(fut)
        fut.add_done_callback(self._on_future_done)

    def _on_future_done(self, fut: Future[None]) -> None:
        with self._futures_lock:
            self._pending_futures.discard(fut)

    def _run_job_wrapper(self, job: _QueuedJob) -> None:
        issue_lock = self._get_issue_lock(job.repo_cfg.repo_key, job.comment.issue_number)
        try:
            with issue_lock:
                self._execute_job(job)
        finally:
            self._unregister_cancel(
                job.repo_cfg.repo_key, job.comment.issue_number, job.cancel_event
            )

    def _handle_control_command(
        self,
        repo_cfg: RepoConfig,
        provider: ForgeProvider,
        comment: Comment,
        cmd: ParsedCommand,
    ) -> None:
        marker = self.config.general.reply_marker
        bot_name = self.config.general.bot_name
        if cmd.mode == "status":
            active = self.store.get_active_tasks(repo_cfg.repo_key)
            recent = self.store.get_recent_tasks(repo_cfg.repo_key, limit=5)
            daily = self.store.get_daily_usage()
            lines = [
                f"- 当前活跃任务数：`{len(active)}`（并发上限：总 `{self.config.general.max_concurrent_jobs}` / 写 `{self.config.general.max_concurrent_write_jobs}`）",
                f"- 今日统计（UTC）：`{daily['jobs']}` 个任务 · `{daily['total_tokens']:,}` tokens",
            ]
            for t in active:
                lines.append(
                    f"  - `{t.job_id}` (#{t.issue_number}, `{t.mode}`, `{t.backend}/{t.model_id}`, status=`{t.status}`)"
                )
            if recent:
                lines.append("- 最近任务：")
                for t in recent:
                    tok_part = f", `{t.total_tokens:,}` tok" if t.total_tokens else ""
                    lines.append(
                        f"  - `{t.job_id}` (#{t.issue_number}, `{t.mode}`, `{t.backend}/{t.model_id}`, status=`{t.status}`{tok_part}, `{t.updated_at}`)"
                    )
            body = render_standard_comment(
                marker=marker,
                title=f"📊 {bot_name} Status",
                body="\n".join(lines),
            )
            provider.post_comment(repo_cfg.slug, comment.issue_number, body)
            return

        if cmd.mode == "usage":
            agy_cfg = self.config.agents.get("agy")
            agy_bin = agy_cfg.bin if agy_cfg else "agy"
            report = self._quota_fetcher(agy_bin)
            daily = self.store.get_daily_usage()
            md = format_quota_markdown(
                report,
                daily,
                max_daily_jobs=self.config.general.max_daily_jobs,
                max_daily_tokens=self.config.general.max_daily_tokens,
                warn_threshold_pct=self.config.general.quota_warn_threshold_pct,
            )
            body = render_standard_comment(
                marker=marker,
                title=f"📈 {bot_name} Usage & Quota",
                body=md,
            )
            provider.post_comment(repo_cfg.slug, comment.issue_number, body)
            return

        if cmd.mode == "cancel":
            n = self._cancel_issue_jobs(repo_cfg.repo_key, comment.issue_number)
            msg = (
                f"已向 #{comment.issue_number} 的 `{n}` 个运行中/排队任务发送取消信号。"
                if n > 0
                else f"#{comment.issue_number} 当前没有正在运行或排队的任务。"
            )
            body = render_standard_comment(
                marker=marker,
                title=f"🛑 {bot_name} Cancel",
                body=msg,
            )
            provider.post_comment(repo_cfg.slug, comment.issue_number, body)
            return

        if cmd.mode == "help":
            triggers = " / ".join(f"`{t}`" for t in self.config.general.triggers)
            backends = ", ".join(f"`{k}`" for k in sorted(self.config.agents.keys()))
            help_md = (
                f"**触发前缀**：{triggers}\n\n"
                "**语法**：`<trigger> [backend] [model] [effort] [yolo|safe] [mode] [自然语言说明...]`\n\n"
                f"- **可用引擎**：{backends}（默认：`{self.config.general.default_backend}`）\n"
                "- **模式**：`ask`（默认只读问答）、`review [deep | security perf tests quality ...]`、`debug`、`plan`、`fix`、`dev`（别名 `do`）、`resume [job_id]`（别名 `continue`）\n"
                "- **权限修饰**：`fix`/`dev` 默认放行权限（`--dangerously-skip-permissions`），加 `safe` 降级；只读模式默认沙箱，加 `yolo` 放行\n"
                "- **控制命令（0 token）**：`status`、`usage`、`cancel`、`help`\n\n"
                "**示例**：\n"
                f"- `{cmd.trigger} review deep`\n"
                f"- `{cmd.trigger} dev 按楼上方案实现`\n"
                f"- `{cmd.trigger} resume job-xxxxxxxxxx 继续完成剩余测试`\n"
                f"- `{cmd.trigger} usage`\n"
            )
            body = render_standard_comment(
                marker=marker,
                title=f"📖 {bot_name} 指令帮助",
                body=help_md,
            )
            provider.post_comment(repo_cfg.slug, comment.issue_number, body)

    def _find_configured_repo_for_sibling(self, sibling: WorkspaceRepo) -> RepoConfig | None:
        sibling_resolved = sibling.path.resolve()
        for rcfg in self.config.repos:
            if rcfg.local_path is not None:
                try:
                    if rcfg.local_path.resolve() == sibling_resolved:
                        return rcfg
                except OSError:
                    pass
        if sibling.remote_url:
            clean_remote = sibling.remote_url.rstrip("/").removesuffix(".git").lower()
            for rcfg in self.config.repos:
                if clean_remote.endswith("/" + rcfg.slug.lower()) or clean_remote.endswith(
                    ":" + rcfg.slug.lower()
                ):
                    return rcfg
        return None

    def _wait_interruptible(
        self,
        delay_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Sleep up to `delay_sec`, returning False immediately if cancelled or stopped."""
        deadline = time.monotonic() + max(0.0, delay_sec)
        while True:
            if (cancel_event is not None and cancel_event.is_set()) or self._stop_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(remaining, 0.2))

    def _run_agent_with_slot(self, runner: AgentRunner, **kwargs: Any) -> AgentResult:
        """Execute `runner.execute` with backend 429 cooldown and automatic `--resume` retries."""
        backend_name = str(
            getattr(getattr(runner, "cfg", None), "name", "")
            or getattr(runner, "name", "")
            or "default"
        ).lower()
        supports_resume = bool(getattr(runner, "supports_resume", False))
        cancel_event: threading.Event | None = kwargs.get("cancel_event")
        on_progress = kwargs.get("on_progress")
        job_id = str(kwargs.get("job_id") or "")
        orig_prompt = str(kwargs.get("prompt") or "")
        current_resume_sid = str(kwargs.get("resume_session_id") or "")

        max_rate_limit_retries = 3
        max_transient_retries = 2
        rate_limit_attempts = 0
        transient_attempts = 0
        total_in = 0
        total_out = 0
        total_tok = 0
        total_elapsed = 0.0
        attempt = 0

        while True:
            admitted, is_probe = self.rate_governor.wait_for_admission(
                backend_name,
                cancel_event=cancel_event,
                stop_event=self._stop_event,
            )
            if not admitted:
                return AgentResult(
                    success=False,
                    text="",
                    structured_json=None,
                    exit_code=-1,
                    elapsed_sec=total_elapsed,
                    raw_log_path=str(self.config.general.work_root / "logs" / f"{job_id}.log"),
                    error_message="Task was cancelled while waiting for rate-limit cooldown.",
                    backend=backend_name,
                    model_id=str(kwargs.get("model_id") or ""),
                    effort=str(kwargs.get("effort") or ""),
                    session_id=current_resume_sid,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    total_tokens=total_tok,
                    error_category="cancelled",
                )

            call_kwargs = dict(kwargs)
            if attempt > 0:
                call_kwargs["job_id"] = f"{job_id}-r{attempt}"
                if current_resume_sid and supports_resume:
                    call_kwargs["resume_session_id"] = current_resume_sid
                    call_kwargs["prompt"] = (
                        "The previous turn was interrupted by a transient model/rate-limit error. "
                        "Continue seamlessly from where you left off and finish the task."
                    )
                else:
                    call_kwargs["prompt"] = orig_prompt

            res: AgentResult | None = None
            try:
                with self._global_sem:
                    res = runner.execute(**call_kwargs)
            finally:
                if is_probe and (res is None or not res.success):
                    self.rate_governor.release_probe(backend_name)

            total_in += res.input_tokens
            total_out += res.output_tokens
            total_tok += res.total_tokens
            total_elapsed += res.elapsed_sec
            if res.session_id:
                current_resume_sid = res.session_id

            if res.success:
                self.rate_governor.on_success(backend_name)
                if attempt == 0:
                    return res
                return replace(
                    res,
                    session_id=current_resume_sid or res.session_id,
                    elapsed_sec=total_elapsed,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    total_tokens=total_tok,
                )

            err_cat = res.error_category
            retry_after = res.retry_after_sec
            if not err_cat and res.error_message:
                err_cat, retry_after = classify_cli_error(res.error_message)

            if err_cat == "rate_limit" and rate_limit_attempts < max_rate_limit_retries:
                rate_limit_attempts += 1
                attempt += 1
                cooldown = self.rate_governor.on_rate_limit(backend_name, retry_after)
                logger.warning(
                    "Job %s hit rate limit on %s (attempt %d/%d); global cooldown %.1fs%s",
                    job_id,
                    backend_name,
                    rate_limit_attempts,
                    max_rate_limit_retries,
                    cooldown,
                    f" (will --resume {current_resume_sid[:12]})"
                    if current_resume_sid and supports_resume
                    else "",
                )
                if on_progress is not None:
                    try:
                        on_progress(
                            {
                                "elapsed_sec": total_elapsed,
                                "session_id": current_resume_sid,
                                "last_event": (
                                    f"429 rate-limited, cooling down {cooldown:.0f}s "
                                    f"(auto-retry {rate_limit_attempts}/{max_rate_limit_retries})"
                                ),
                                "total_tokens": total_tok,
                            }
                        )
                    except Exception:
                        pass
                continue

            if err_cat == "transient" and transient_attempts < max_transient_retries:
                transient_attempts += 1
                attempt += 1
                delay = retry_after or (self._transient_retry_base_sec * transient_attempts)
                logger.warning(
                    "Job %s hit transient error on %s (attempt %d/%d); retrying in %.1fs: %s",
                    job_id,
                    backend_name,
                    transient_attempts,
                    max_transient_retries,
                    delay,
                    res.error_message[:160],
                )
                if on_progress is not None:
                    try:
                        on_progress(
                            {
                                "elapsed_sec": total_elapsed,
                                "session_id": current_resume_sid,
                                "last_event": (
                                    f"transient error, retrying in {delay:.0f}s "
                                    f"({transient_attempts}/{max_transient_retries})"
                                ),
                                "total_tokens": total_tok,
                            }
                        )
                    except Exception:
                        pass
                if not self._wait_interruptible(delay, cancel_event):
                    return replace(
                        res,
                        error_message="Task was cancelled during retry backoff.",
                        error_category="cancelled",
                        session_id=current_resume_sid or res.session_id,
                        elapsed_sec=total_elapsed,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_tok,
                    )
                continue

            if err_cat == "rate_limit":
                self.rate_governor.on_rate_limit(backend_name, retry_after)

            return replace(
                res,
                session_id=current_resume_sid or res.session_id,
                elapsed_sec=total_elapsed,
                input_tokens=total_in,
                output_tokens=total_out,
                total_tokens=total_tok,
                error_category=err_cat or res.error_category,
                retry_after_sec=retry_after,
            )

    def _execute_job(self, job: _QueuedJob) -> None:
        repo_key = job.repo_cfg.repo_key
        marker = self.config.general.reply_marker
        bot_name = self.config.general.bot_name
        branch_prefix = self.config.general.branch_prefix
        effective_mode = job.effective_mode
        is_write_mode = effective_mode in ("fix", "dev")

        if job.cancel_event.is_set():
            self.store.update_task(job.job_id, status="cancelled", error="Cancelled before start")
            job.provider.update_comment(
                job.repo_cfg.slug,
                job.reply_comment_id,
                render_standard_comment(
                    marker=marker,
                    title=f"🛑 任务已取消 (`{job.job_id}`)",
                    body="该任务在开始执行前被取消。",
                ),
                fallback_issue_number=job.comment.issue_number,
            )
            return

        self.store.update_task(job.job_id, status="running")
        worktree_path: Path | None = None
        extra_wt_root: Path | None = None
        workspace_repos: list[WorkspaceRepo] = []
        started = time.monotonic()
        issue_html_url = job.comment.html_url
        last_snap = ProgressSnapshot(
            job_id=job.job_id,
            bot_name=bot_name,
            repo_slug=job.repo_cfg.slug,
            issue_number=job.comment.issue_number,
            mode=effective_mode,
            backend=job.cmd.backend,
            model_id=job.cmd.model_id,
            html_url=issue_html_url,
        )
        accumulated_tokens = {"input": 0, "output": 0, "total": 0}
        accumulated_sessions: list[str] = []
        saved_patch_path = ""
        created_pr_url = ""

        write_slot_acquired = False
        try:
            if is_write_mode:
                self._write_sem.acquire()
                write_slot_acquired = True

            issue = job.provider.get_issue_or_pr(job.repo_cfg.slug, job.comment.issue_number)
            if issue.html_url:
                issue_html_url = issue.html_url
            self.store.update_task(
                job.job_id,
                issue_title=issue.title or None,
                issue_url=issue_html_url or None,
                branch=issue.head_branch or None,
                last_event="preparing worktree",
            )
            last_snap = ProgressSnapshot(
                job_id=job.job_id,
                bot_name=bot_name,
                repo_slug=job.repo_cfg.slug,
                issue_number=job.comment.issue_number,
                mode=effective_mode,
                backend=job.cmd.backend,
                model_id=job.cmd.model_id,
                html_url=issue_html_url,
            )
            self.notifier.on_job_started(last_snap)

            thread = job.provider.list_thread_comments(job.repo_cfg.slug, job.comment.issue_number)

            create_branch: str | None = None
            target_branch_for_push = ""
            pr_base_for_new_pr = issue.base_branch or "main"
            open_draft_pr = False

            use_local = job.repo_cfg.local_path is not None
            branch_ref_prefix = "refs/remotes/coding-bot" if use_local else "refs/heads"
            pr_ref = (
                f"refs/remotes/coding-bot/pr/{issue.number}"
                if use_local
                else f"refs/remotes/origin/pr/{issue.number}"
            )

            if issue.is_pr:
                target_ref = issue.head_sha or f"{branch_ref_prefix}/{issue.head_branch}"
                fetch_refs = (f"+refs/pull/{issue.number}/head:{pr_ref}",)
                if not issue.head_sha:
                    target_ref = pr_ref

                if is_write_mode:
                    is_own_pr = issue.author == job.comment.author
                    if (
                        is_own_pr or job.repo_cfg.allow_push_others_pr
                    ) and not is_protected_branch(
                        issue.head_branch, job.repo_cfg.protected_branches
                    ):
                        target_branch_for_push = issue.head_branch
                        create_branch = issue.head_branch
                    else:
                        safe_branch = (
                            f"{branch_prefix}/{effective_mode}-pr-{issue.number}-{job.job_id[-6:]}"
                        )
                        target_branch_for_push = safe_branch
                        create_branch = safe_branch
                        pr_base_for_new_pr = issue.head_branch or issue.base_branch
                        open_draft_pr = True
            else:
                target_ref = f"{branch_ref_prefix}/{issue.base_branch}"
                fetch_refs = ()
                if is_write_mode:
                    new_branch = (
                        f"{branch_prefix}/{effective_mode}-issue-{issue.number}-{job.job_id[-6:]}"
                    )
                    target_branch_for_push = new_branch
                    create_branch = new_branch
                    pr_base_for_new_pr = issue.base_branch or "main"
                    open_draft_pr = True

            if target_branch_for_push:
                self.store.update_task(job.job_id, branch=target_branch_for_push)

            clone_url = issue.base_clone_url or job.provider.repo_clone_url(job.repo_cfg.slug)
            with self._get_repo_git_lock(repo_key):
                worktree_path = self.git_mgr.prepare_worktree(
                    repo_key=repo_key,
                    clone_url=clone_url,
                    token=job.token,
                    target_ref=target_ref,
                    job_id=job.job_id,
                    create_branch=create_branch,
                    fetch_refs=fetch_refs,
                    local_path=job.repo_cfg.local_path,
                )

            exclude_paths: set[Path] = set()
            if job.repo_cfg.local_path is not None and job.repo_cfg.local_path.exists():
                exclude_paths.add(job.repo_cfg.local_path.resolve())
            workspace_repos = discover_workspace_repos(
                self.config.general.workspace_roots, exclude_paths=exclude_paths
            )
            extra_dir_list: list[Path] = [
                r for r in self.config.general.workspace_roots if r.is_dir()
            ]
            if is_write_mode and workspace_repos:
                extra_wt_root = self.git_mgr.worktrees_dir / f"{job.job_id}__extra"
                extra_wt_root.mkdir(parents=True, exist_ok=True)
                extra_dir_list.append(extra_wt_root)
            extra_dirs = tuple(extra_dir_list)
            workspace_section = format_workspace_catalog(
                workspace_repos, write_mode=is_write_mode, extra_wt_root=extra_wt_root
            )
            effective_skip_permissions = (
                job.cmd.skip_permissions
                if job.cmd.skip_permissions is not None
                else (is_write_mode and self.config.general.skip_permissions_on_write)
            )

            last_event_persisted_at = 0.0
            last_event_persisted_val = ""

            def _on_progress(ev: dict[str, Any]) -> None:
                nonlocal last_snap, last_event_persisted_at, last_event_persisted_val
                sid = str(ev.get("session_id") or "")
                if sid and sid not in accumulated_sessions:
                    accumulated_sessions.append(sid)
                    self.store.update_task(job.job_id, session_id=",".join(accumulated_sessions))
                ev_text = str(ev.get("last_event") or "")
                now_mono = time.monotonic()
                is_important_ev = any(
                    k in ev_text.lower() for k in ("429", "rate-limit", "retrying", "cooldown")
                )
                if ev_text and ev_text != last_event_persisted_val and (
                    is_important_ev or (now_mono - last_event_persisted_at) >= 10.0
                ):
                    last_event_persisted_at = now_mono
                    last_event_persisted_val = ev_text
                    self.store.update_task(job.job_id, last_event=ev_text[:200])
                last_snap = ProgressSnapshot(
                    job_id=job.job_id,
                    bot_name=bot_name,
                    repo_slug=job.repo_cfg.slug,
                    issue_number=job.comment.issue_number,
                    mode=effective_mode,
                    backend=job.cmd.backend,
                    model_id=job.cmd.model_id,
                    elapsed_sec=float(ev.get("elapsed_sec") or (now_mono - started)),
                    last_activity_age_sec=float(ev.get("last_activity_age_sec") or 0.0),
                    step_count=int(ev.get("step_count") or 0),
                    last_event=ev_text,
                    total_tokens=int(ev.get("total_tokens") or 0),
                    html_url=issue_html_url,
                )
                self.notifier.on_job_progress(last_snap)

            diff_text = ""
            touched_files: list[str] = []
            if issue.is_pr and issue.base_sha and issue.head_sha:
                diff_text = self.git_mgr.get_diff(worktree_path, issue.base_sha, issue.head_sha)
                touched_files = self.git_mgr.get_changed_files(
                    worktree_path, issue.base_sha, issue.head_sha
                )
            elif issue.is_pr and issue.base_branch:
                diff_text = self.git_mgr.get_diff(
                    worktree_path, f"{branch_ref_prefix}/{issue.base_branch}", "HEAD"
                )
                touched_files = self.git_mgr.get_changed_files(
                    worktree_path, f"{branch_ref_prefix}/{issue.base_branch}", "HEAD"
                )

            repo_ctx = load_repo_context(
                worktree_path,
                explicit_pr_templates=job.repo_cfg.pr_templates,
                touched_files=touched_files,
            )
            runner = self._runners[job.cmd.backend]
            timeout_sec = self.config.get_mode_defaults(effective_mode).timeout_sec
            idle_timeout_sec = self.config.general.idle_timeout_sec

            if effective_mode == "review":
                final_body, session_ids, tok_stats = self._run_review(
                    job=job,
                    issue=issue,
                    thread=thread,
                    diff_text=diff_text,
                    repo_ctx=repo_ctx,
                    worktree_path=worktree_path,
                    runner=runner,
                    timeout_sec=timeout_sec,
                    idle_timeout_sec=idle_timeout_sec,
                    started=started,
                    extra_dirs=extra_dirs,
                    skip_permissions=effective_skip_permissions,
                    workspace_section=workspace_section,
                    on_progress=_on_progress,
                )
            elif is_write_mode:
                final_body, session_ids, tok_stats, created_pr_url = self._run_write_mode(
                    job=job,
                    effective_mode=effective_mode,
                    issue=issue,
                    thread=thread,
                    diff_text=diff_text,
                    repo_ctx=repo_ctx,
                    worktree_path=worktree_path,
                    runner=runner,
                    timeout_sec=timeout_sec,
                    idle_timeout_sec=idle_timeout_sec,
                    started=started,
                    target_branch=target_branch_for_push,
                    open_draft_pr=open_draft_pr,
                    pr_base=pr_base_for_new_pr,
                    clone_url=clone_url,
                    extra_dirs=extra_dirs,
                    skip_permissions=effective_skip_permissions,
                    workspace_section=workspace_section,
                    extra_wt_root=extra_wt_root,
                    workspace_repos=workspace_repos,
                    on_progress=_on_progress,
                )
            else:
                final_body, session_ids, tok_stats = self._run_readonly_mode(
                    job=job,
                    effective_mode=effective_mode,
                    issue=issue,
                    thread=thread,
                    diff_text=diff_text,
                    repo_ctx=repo_ctx,
                    worktree_path=worktree_path,
                    runner=runner,
                    timeout_sec=timeout_sec,
                    idle_timeout_sec=idle_timeout_sec,
                    started=started,
                    extra_dirs=extra_dirs,
                    skip_permissions=effective_skip_permissions,
                    workspace_section=workspace_section,
                    on_progress=_on_progress,
                )

            accumulated_tokens = tok_stats
            for s in session_ids:
                if s and s not in accumulated_sessions:
                    accumulated_sessions.append(s)

            if not is_write_mode and self.git_mgr.has_uncommitted_changes(worktree_path):
                logger.warning(
                    "Read-only job %s left uncommitted changes in worktree; discarding.",
                    job.job_id,
                )

            joined_sessions = ",".join(s for s in accumulated_sessions if s)
            comment_update_warn = ""
            try:
                job.provider.update_comment(
                    job.repo_cfg.slug,
                    job.reply_comment_id,
                    final_body,
                    fallback_issue_number=job.comment.issue_number,
                )
            except Exception as exc:
                logger.warning(
                    "Job %s completed (pr=%s) but failed to update forge comment %s: %s",
                    job.job_id,
                    created_pr_url or "none",
                    job.reply_comment_id,
                    exc,
                )
                comment_update_warn = f"（注意：Gitea 评论回写因网络超时失败，但任务/PR 已完成）"
            final_status = "cancelled" if job.cancel_event.is_set() else "succeeded"
            self.store.update_task(
                job.job_id,
                status=final_status,
                session_id=joined_sessions or None,
                input_tokens=accumulated_tokens["input"],
                output_tokens=accumulated_tokens["output"],
                total_tokens=accumulated_tokens["total"],
                last_event="completed" if final_status == "succeeded" else final_status,
            )
            final_snap = ProgressSnapshot(
                job_id=job.job_id,
                bot_name=bot_name,
                repo_slug=job.repo_cfg.slug,
                issue_number=job.comment.issue_number,
                mode=effective_mode,
                backend=job.cmd.backend,
                model_id=job.cmd.model_id,
                elapsed_sec=time.monotonic() - started,
                step_count=last_snap.step_count,
                last_event="completed",
                total_tokens=accumulated_tokens["total"] or last_snap.total_tokens,
                html_url=issue_html_url,
            )
            self.notifier.on_job_finished(
                final_snap,
                status=final_status,
                pr_url=created_pr_url,
                summary=comment_update_warn,
            )

        except Exception as exc:
            was_cancelled = job.cancel_event.is_set()
            if was_cancelled:
                logger.info("Job %s cancelled: %s", job.job_id, exc)
            else:
                logger.exception("Job %s failed: %s", job.job_id, exc)
            # Preserve uncommitted write-mode work as `.patch` file(s) before cleanup.
            saved_patches: list[str] = []
            if is_write_mode and worktree_path is not None and worktree_path.is_dir():
                patch_target = self.config.general.work_root / "patches" / f"{job.job_id}.patch"
                if self.git_mgr.save_patch(worktree_path, patch_target):
                    saved_patches.append(str(patch_target))
                    logger.info("Saved uncommitted changes for failed job %s to %s", job.job_id, patch_target)
            if is_write_mode and extra_wt_root is not None and extra_wt_root.is_dir():
                for child in sorted(extra_wt_root.iterdir(), key=lambda p: p.name.lower()):
                    if child.is_dir():
                        sib_patch = (
                            self.config.general.work_root
                            / "patches"
                            / f"{job.job_id}-{child.name}.patch"
                        )
                        if self.git_mgr.save_patch(child, sib_patch):
                            saved_patches.append(str(sib_patch))
                            logger.info(
                                "Saved uncommitted sibling changes for failed job %s (%s) to %s",
                                job.job_id,
                                child.name,
                                sib_patch,
                            )
            saved_patch_path = ", ".join(saved_patches)

            joined_sessions = ",".join(s for s in accumulated_sessions if s)
            err_status = "cancelled" if was_cancelled else "failed"
            self.store.update_task(
                job.job_id,
                status=err_status,
                error=str(exc),
                session_id=joined_sessions or None,
                input_tokens=accumulated_tokens["input"],
                output_tokens=accumulated_tokens["output"],
                total_tokens=accumulated_tokens["total"],
                patch_path=saved_patch_path or None,
                last_event=err_status,
            )
            err_lines = (
                ["该任务已被取消。"]
                if was_cancelled
                else [f"错误详情：\n```\n{exc}\n```"]
            )
            if saved_patch_path:
                err_lines.append(
                    f"\n💾 **未推送改动已自动备份**：`{saved_patch_path}`（可用 `git apply` 恢复，无需重跑）。"
                )
            if joined_sessions:
                err_lines.append(
                    f"\n🔁 **支持断点续跑**：回复 `{job.cmd.trigger} resume {job.job_id}` 可接着当前会话继续。"
                )
            err_body = render_standard_comment(
                marker=marker,
                title=(
                    f"🛑 {bot_name} 任务已取消 (`{effective_mode}`)"
                    if was_cancelled
                    else f"❌ {bot_name} 执行失败 (`{effective_mode}`)"
                ),
                body="\n".join(err_lines),
                meta={
                    "backend": job.cmd.backend,
                    "model_id": job.cmd.model_id,
                    "effort": job.cmd.effort,
                    "mode": effective_mode,
                    "elapsed_sec": time.monotonic() - started,
                },
            )
            try:
                job.provider.update_comment(
                    job.repo_cfg.slug,
                    job.reply_comment_id,
                    err_body,
                    fallback_issue_number=job.comment.issue_number,
                )
            except Exception:
                logger.exception("Failed to update error comment for job %s", job.job_id)

            fail_snap = ProgressSnapshot(
                job_id=job.job_id,
                bot_name=bot_name,
                repo_slug=job.repo_cfg.slug,
                issue_number=job.comment.issue_number,
                mode=effective_mode,
                backend=job.cmd.backend,
                model_id=job.cmd.model_id,
                elapsed_sec=time.monotonic() - started,
                step_count=last_snap.step_count,
                last_event=err_status,
                total_tokens=accumulated_tokens["total"] or last_snap.total_tokens,
                html_url=issue_html_url,
            )
            self.notifier.on_job_finished(
                fail_snap,
                status=err_status,
                error="" if was_cancelled else str(exc),
                patch_path=saved_patch_path,
            )
        finally:
            if extra_wt_root is not None:
                self.git_mgr.cleanup_extra_worktrees(extra_wt_root, workspace_repos)
            if worktree_path is not None:
                with self._get_repo_git_lock(repo_key):
                    self.git_mgr.cleanup_worktree(repo_key, worktree_path)
            if write_slot_acquired:
                self._write_sem.release()

    def _run_review(
        self,
        *,
        job: _QueuedJob,
        issue: IssueOrPR,
        thread: list[Comment],
        diff_text: str,
        repo_ctx: RepoContext,
        worktree_path: Path,
        runner: AgentRunner,
        timeout_sec: int,
        idle_timeout_sec: int,
        started: float,
        extra_dirs: tuple[Path, ...],
        skip_permissions: bool,
        workspace_section: str,
        on_progress: Callable[[dict[str, Any]], None],
    ) -> tuple[str, list[str], dict[str, int]]:
        marker = self.config.general.reply_marker
        prompts_dir = self.config.general.prompts_dir
        range_str = (
            f"{issue.base_sha[:7]}..{issue.head_sha[:7]}"
            if issue.base_sha and issue.head_sha
            else (f"{issue.base_branch}..{issue.head_branch}" if issue.is_pr else issue.base_branch)
        )

        if not job.cmd.deep:
            prompt = (
                job.cmd.instruction or "Continue the review from where you left off."
                if job.resume_session_id
                else build_review_prompt(
                    cmd=job.cmd,
                    issue=issue,
                    thread=thread,
                    diff_text=diff_text,
                    repo_ctx=repo_ctx,
                    prompts_dir=prompts_dir,
                    workspace_section=workspace_section,
                )
            )
            res = self._run_agent_with_slot(
                runner,
                job_id=job.job_id,
                worktree_path=worktree_path,
                prompt=prompt,
                mode="review",
                model_id=job.cmd.model_id,
                effort=job.cmd.effort,
                timeout_sec=timeout_sec,
                idle_timeout_sec=idle_timeout_sec,
                cancel_event=job.cancel_event,
                extra_dirs=extra_dirs,
                skip_permissions=skip_permissions,
                resume_session_id=job.resume_session_id,
                on_progress=on_progress,
            )
            tok = {
                "input": res.input_tokens,
                "output": res.output_tokens,
                "total": res.total_tokens,
            }
            if not res.success:
                if res.session_id:
                    self.store.update_task(job.job_id, session_id=res.session_id)
                raise RuntimeError(res.error_message)
            review_json = res.structured_json or extract_json_block(res.text)
            rendered = render_review_comment(
                marker=marker,
                review_data=review_json,
                raw_text=res.text,
                meta={
                    "backend": job.cmd.backend,
                    "model_id": job.cmd.model_id,
                    "effort": job.cmd.effort,
                    "mode": "review",
                    "range": range_str,
                    "elapsed_sec": time.monotonic() - started,
                    "lenses": list(job.cmd.lenses),
                },
                confidence_threshold=self.config.general.confidence_threshold,
                custom_formatter_cmd=job.repo_cfg.comment_formatter_cmd,
            )
            return rendered, ([res.session_id] if res.session_id else []), tok

        candidate_payloads: list[dict[str, Any]] = []
        session_ids: list[str] = []
        tot_in = tot_out = tot_all = 0
        with ThreadPoolExecutor(max_workers=len(DEEP_LENS_GROUPS)) as pool:
            futures = []
            for group_name, group_lenses in DEEP_LENS_GROUPS:
                prompt = build_review_prompt(
                    cmd=job.cmd,
                    issue=issue,
                    thread=thread,
                    diff_text=diff_text,
                    repo_ctx=repo_ctx,
                    lenses=group_lenses,
                    prompts_dir=prompts_dir,
                    workspace_section=workspace_section,
                )
                futures.append(
                    (
                        group_name,
                        pool.submit(
                            self._run_agent_with_slot,
                            runner,
                            job_id=f"{job.job_id}-{group_name}",
                            worktree_path=worktree_path,
                            prompt=prompt,
                            mode="review",
                            model_id=job.cmd.model_id,
                            effort=job.cmd.effort,
                            timeout_sec=timeout_sec,
                            idle_timeout_sec=idle_timeout_sec,
                            cancel_event=job.cancel_event,
                            extra_dirs=extra_dirs,
                            skip_permissions=skip_permissions,
                            on_progress=on_progress,
                        ),
                    )
                )

            for group_name, fut in futures:
                res = fut.result()
                tot_in += res.input_tokens
                tot_out += res.output_tokens
                tot_all += res.total_tokens
                if res.session_id:
                    session_ids.append(res.session_id)
                if not res.success:
                    candidate_payloads.append(
                        {"group": group_name, "error": res.error_message, "findings": []}
                    )
                    continue
                parsed = res.structured_json or extract_json_block(res.text) or {"raw": res.text}
                candidate_payloads.append({"group": group_name, **parsed})

        if job.cancel_event.is_set():
            if session_ids:
                self.store.update_task(job.job_id, session_id=",".join(session_ids))
            raise RuntimeError("Deep review cancelled.")

        verifier_prompt = build_verifier_prompt(
            cmd=job.cmd,
            issue=issue,
            diff_text=diff_text,
            repo_ctx=repo_ctx,
            candidate_payloads=candidate_payloads,
            prompts_dir=prompts_dir,
            workspace_section=workspace_section,
        )
        ver_res = self._run_agent_with_slot(
            runner,
            job_id=f"{job.job_id}-verifier",
            worktree_path=worktree_path,
            prompt=verifier_prompt,
            mode="review",
            model_id=job.cmd.model_id,
            effort=job.cmd.effort,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            cancel_event=job.cancel_event,
            extra_dirs=extra_dirs,
            skip_permissions=skip_permissions,
            on_progress=on_progress,
        )
        tot_in += ver_res.input_tokens
        tot_out += ver_res.output_tokens
        tot_all += ver_res.total_tokens
        if ver_res.session_id:
            session_ids.append(ver_res.session_id)
        if not ver_res.success:
            if session_ids:
                self.store.update_task(job.job_id, session_id=",".join(session_ids))
            raise RuntimeError(ver_res.error_message)
        verified_json = ver_res.structured_json or extract_json_block(ver_res.text)
        rendered = render_review_comment(
            marker=marker,
            review_data=verified_json,
            raw_text=ver_res.text,
            meta={
                "backend": job.cmd.backend,
                "model_id": job.cmd.model_id,
                "effort": job.cmd.effort,
                "mode": "review (deep)",
                "range": range_str,
                "elapsed_sec": time.monotonic() - started,
                "lenses": list(job.cmd.lenses),
            },
            confidence_threshold=self.config.general.confidence_threshold,
            custom_formatter_cmd=job.repo_cfg.comment_formatter_cmd,
        )
        return rendered, session_ids, {"input": tot_in, "output": tot_out, "total": tot_all}

    def _run_readonly_mode(
        self,
        *,
        job: _QueuedJob,
        effective_mode: str,
        issue: IssueOrPR,
        thread: list[Comment],
        diff_text: str,
        repo_ctx: RepoContext,
        worktree_path: Path,
        runner: AgentRunner,
        timeout_sec: int,
        idle_timeout_sec: int,
        started: float,
        extra_dirs: tuple[Path, ...],
        skip_permissions: bool,
        workspace_section: str,
        on_progress: Callable[[dict[str, Any]], None],
    ) -> tuple[str, list[str], dict[str, int]]:
        bot_name = self.config.general.bot_name
        prompt = (
            job.cmd.instruction or "Continue your analysis from where you left off."
            if job.resume_session_id
            else build_mode_prompt(
                cmd=job.cmd,
                issue=issue,
                thread=thread,
                diff_text=diff_text,
                repo_ctx=repo_ctx,
                prompts_dir=self.config.general.prompts_dir,
                workspace_section=workspace_section,
            )
        )
        res = self._run_agent_with_slot(
            runner,
            job_id=job.job_id,
            worktree_path=worktree_path,
            prompt=prompt,
            mode=effective_mode,
            model_id=job.cmd.model_id,
            effort=job.cmd.effort,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            cancel_event=job.cancel_event,
            extra_dirs=extra_dirs,
            skip_permissions=skip_permissions,
            resume_session_id=job.resume_session_id,
            on_progress=on_progress,
        )
        tok = {"input": res.input_tokens, "output": res.output_tokens, "total": res.total_tokens}
        if not res.success:
            if res.session_id:
                self.store.update_task(job.job_id, session_id=res.session_id)
            raise RuntimeError(res.error_message)
        titles = {
            "ask": f"💬 {bot_name} Answer",
            "debug": f"🔍 {bot_name} Debug Report",
            "plan": f"📐 {bot_name} Implementation Plan",
        }
        rendered = render_standard_comment(
            marker=self.config.general.reply_marker,
            title=titles.get(effective_mode, f"🧪 {bot_name} ({effective_mode})"),
            body=res.text,
            meta={
                "backend": job.cmd.backend,
                "model_id": job.cmd.model_id,
                "effort": job.cmd.effort,
                "mode": effective_mode,
                "elapsed_sec": time.monotonic() - started,
            },
        )
        return rendered, ([res.session_id] if res.session_id else []), tok

    def _run_write_mode(
        self,
        *,
        job: _QueuedJob,
        effective_mode: str,
        issue: IssueOrPR,
        thread: list[Comment],
        diff_text: str,
        repo_ctx: RepoContext,
        worktree_path: Path,
        runner: AgentRunner,
        timeout_sec: int,
        idle_timeout_sec: int,
        started: float,
        target_branch: str,
        open_draft_pr: bool,
        pr_base: str,
        clone_url: str,
        extra_dirs: tuple[Path, ...],
        skip_permissions: bool,
        workspace_section: str,
        extra_wt_root: Path | None,
        workspace_repos: list[WorkspaceRepo],
        on_progress: Callable[[dict[str, Any]], None],
    ) -> tuple[str, list[str], dict[str, int], str]:
        bot_name = self.config.general.bot_name
        branch_prefix = self.config.general.branch_prefix
        if job.resume_session_id:
            resume_lines = [
                job.cmd.instruction or "Continue implementing and verifying from where you left off.",
                "",
                "## Resumed Run Worktree Paths (previous worktrees were cleaned up)",
                f"- Primary worktree (`cwd`): `{worktree_path}`",
            ]
            if extra_wt_root is not None:
                resume_lines.append(
                    f"- Cross-repo extra worktree root: `{extra_wt_root}` "
                    f"(if editing a sibling repo `<name>`, create a fresh detached worktree via "
                    f"`git -C <sibling_path> worktree add --detach {extra_wt_root}/<name> HEAD`, "
                    f"make edits ONLY inside `{extra_wt_root}/<name>`, and leave them uncommitted "
                    f"without running `git commit`/`git push` so the daemon can commit, push, and open a PR)."
                )
            prompt = "\n".join(resume_lines)
        else:
            prompt = build_mode_prompt(
                cmd=job.cmd,
                issue=issue,
                thread=thread,
                diff_text=diff_text,
                repo_ctx=repo_ctx,
                prompts_dir=self.config.general.prompts_dir,
                workspace_section=workspace_section,
            )
        res = self._run_agent_with_slot(
            runner,
            job_id=job.job_id,
            worktree_path=worktree_path,
            prompt=prompt,
            mode=effective_mode,
            model_id=job.cmd.model_id,
            effort=job.cmd.effort,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            cancel_event=job.cancel_event,
            extra_dirs=extra_dirs,
            skip_permissions=skip_permissions,
            resume_session_id=job.resume_session_id,
            on_progress=on_progress,
        )
        tok = {"input": res.input_tokens, "output": res.output_tokens, "total": res.total_tokens}
        if not res.success:
            if res.session_id:
                self.store.update_task(job.job_id, session_id=res.session_id)
            raise RuntimeError(res.error_message)

        meta = {
            "backend": job.cmd.backend,
            "model_id": job.cmd.model_id,
            "effort": job.cmd.effort,
            "mode": effective_mode,
            "elapsed_sec": time.monotonic() - started,
        }
        sessions = [res.session_id] if res.session_id else []

        primary_dirty = self.git_mgr.has_uncommitted_changes(worktree_path)
        dirty_siblings: list[tuple[WorkspaceRepo, Path]] = []
        if extra_wt_root is not None and extra_wt_root.is_dir():
            by_name = {r.name: r for r in workspace_repos}
            for child in sorted(extra_wt_root.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and child.name in by_name:
                    if self.git_mgr.has_uncommitted_changes(child):
                        dirty_siblings.append((by_name[child.name], child))

        if not primary_dirty and not dirty_siblings:
            rendered = render_standard_comment(
                marker=self.config.general.reply_marker,
                title=f"ℹ️ {bot_name} `{effective_mode}` — 未产生代码改动",
                body=res.text or "工作区无文件变更，未创建提交或 PR。",
                meta=meta,
            )
            return rendered, sessions, tok, ""

        payload = res.structured_json or extract_json_block(res.text) or {}
        commit_msg = str(
            payload.get("commit_message")
            or f"{effective_mode}: address #{issue.number} via coding-bot"
        ).strip()
        summary_text = str(payload.get("summary") or res.text).strip()
        extra_lines: list[str] = []
        created_pr_url = ""
        pushed_commit_sha = ""
        target_pr_number = issue.number if issue.is_pr else 0
        target_pr_url = issue.html_url if issue.is_pr else ""
        post_push_sections: list[str] = []
        created_pr_records: list[dict[str, Any]] = []

        if primary_dirty:
            commit_sha = self.git_mgr.commit_and_push(
                worktree_path=worktree_path,
                branch=target_branch,
                commit_message=commit_msg,
                token=job.token,
                protected_patterns=job.repo_cfg.protected_branches,
                clone_url=clone_url,
            )
            pushed_commit_sha = commit_sha
            extra_lines.append(f"- **Branch**: `{target_branch}`")
            extra_lines.append(f"- **Commit**: `{commit_sha[:12]}`")

            if open_draft_pr:
                pr_title = str(
                    payload.get("pr_title") or f"{effective_mode}: #{issue.number} {issue.title}"
                ).strip()
                pr_body = str(payload.get("pr_body") or summary_text).strip()

                template_warnings: list[str] = []
                if repo_ctx.pr_templates:
                    first_tpl = next(iter(repo_ctx.pr_templates.values()))
                    template_warnings = validate_pr_body_against_template(pr_body, first_tpl)

                pr_num, pr_url = job.provider.create_draft_pr(
                    job.repo_cfg.slug,
                    pr_title,
                    pr_body,
                    target_branch,
                    pr_base,
                )
                created_pr_url = pr_url
                target_pr_number = pr_num
                target_pr_url = pr_url
                created_pr_records.append(
                    {
                        "repo": job.repo_cfg.slug,
                        "number": pr_num,
                        "url": pr_url,
                        "branch": target_branch,
                    }
                )
                self.store.update_task(
                    job.job_id,
                    pr_urls=json.dumps(created_pr_records, ensure_ascii=False),
                )
                extra_lines.append(f"- **PR**: #{pr_num} {pr_url}")
                if template_warnings:
                    extra_lines.append(
                        "- **PR Template 提示**: " + "; ".join(template_warnings)
                    )

            post_push_task = str(payload.get("post_push_task") or "").strip()
            pp_lines, pp_section, pp_sessions, pp_tok = self._run_post_push_phase(
                job=job,
                effective_mode=effective_mode,
                issue=issue,
                worktree_path=worktree_path,
                runner=runner,
                timeout_sec=timeout_sec,
                idle_timeout_sec=idle_timeout_sec,
                extra_dirs=extra_dirs,
                skip_permissions=skip_permissions,
                target_branch=target_branch,
                pr_base=pr_base,
                commit_sha=pushed_commit_sha,
                pr_number=target_pr_number,
                pr_url=target_pr_url,
                post_push_task=post_push_task,
                on_progress=on_progress,
            )
            extra_lines.extend(pp_lines)
            if pp_section:
                post_push_sections.append(pp_section)
            for s in pp_sessions:
                if s and s not in sessions:
                    sessions.append(s)
            tok["input"] += pp_tok["input"]
            tok["output"] += pp_tok["output"]
            tok["total"] += pp_tok["total"]

        for sibling, sub_wt in dirty_siblings:
            sib_cfg = self._find_configured_repo_for_sibling(sibling)
            if sib_cfg is None:
                sib_patch = (
                    self.config.general.work_root
                    / "patches"
                    / f"{job.job_id}-{sibling.name}.patch"
                )
                if self.git_mgr.save_patch(sub_wt, sib_patch):
                    logger.info(
                        "Saved unconfigured sibling changes for %s (%s) to %s",
                        job.job_id,
                        sibling.name,
                        sib_patch,
                    )
                    extra_lines.append(
                        f"- **Cross-Repo (`{sibling.name}`)**: 该仓库未在 `config.toml` 配置，已跳过自动推送；"
                        f"改动已完整备份至 `{sib_patch}`（可在 `{sibling.path}` 执行 `git apply {sib_patch}` 恢复，或将其加入 `config.toml` 以自动开联动 Draft PR）。"
                    )
                else:
                    extra_lines.append(
                        f"- **Cross-Repo (`{sibling.name}`)**: 检测到跨仓修改，但该仓库未在 `config.toml` 配置，已跳过自动推送。"
                    )
                continue
            sib_provider = self._providers[sib_cfg.provider]
            sib_token = self._tokens[sib_cfg.provider]
            sib_branch = f"{branch_prefix}/{effective_mode}-xref-{issue.number}-{job.job_id[-6:]}"
            sib_clone_url = sib_provider.repo_clone_url(sib_cfg.slug)
            sib_base_branch = self.git_mgr.detect_default_branch(sibling.path, fallback="main")
            sib_sha = self.git_mgr.commit_and_push(
                worktree_path=sub_wt,
                branch=sib_branch,
                commit_message=commit_msg,
                token=sib_token,
                protected_patterns=sib_cfg.protected_branches,
                clone_url=sib_clone_url,
            )
            xref_title = (
                str(payload.get("pr_title")).strip()
                if (not primary_dirty and payload.get("pr_title"))
                else f"{effective_mode}: cross-repo for {job.repo_cfg.slug}#{issue.number} {issue.title}"
            )
            xref_body = (
                f"Related to `{job.repo_cfg.slug}#{issue.number}`"
                + (f" ({issue.html_url})" if issue.html_url else "")
                + f"\n\n{summary_text}"
            )
            sib_pr_num, sib_pr_url = sib_provider.create_draft_pr(
                sib_cfg.slug,
                xref_title,
                xref_body,
                sib_branch,
                sib_base_branch,
            )
            if not created_pr_url:
                created_pr_url = sib_pr_url
            created_pr_records.append(
                {
                    "repo": sib_cfg.slug,
                    "number": sib_pr_num,
                    "url": sib_pr_url,
                    "branch": sib_branch,
                }
            )
            self.store.update_task(
                job.job_id,
                pr_urls=json.dumps(created_pr_records, ensure_ascii=False),
            )
            extra_lines.append(
                f"- **Cross-Repo Draft PR (`{sib_cfg.slug}`)**: #{sib_pr_num} {sib_pr_url} "
                f"(branch `{sib_branch}`, commit `{sib_sha[:12]}`)"
            )

        final_md = "\n".join(extra_lines) + "\n\n" + summary_text
        if post_push_sections:
            final_md = final_md + "\n\n" + "\n\n".join(post_push_sections)
        meta["elapsed_sec"] = time.monotonic() - started
        rendered = render_standard_comment(
            marker=self.config.general.reply_marker,
            title=f"✅ {bot_name} `{effective_mode}` 完成",
            body=final_md,
            meta=meta,
        )
        return rendered, sessions, tok, created_pr_url

    def _run_post_push_phase(
        self,
        *,
        job: _QueuedJob,
        effective_mode: str,
        issue: IssueOrPR,
        worktree_path: Path,
        runner: AgentRunner,
        timeout_sec: int,
        idle_timeout_sec: int,
        extra_dirs: tuple[Path, ...],
        skip_permissions: bool,
        target_branch: str,
        pr_base: str,
        commit_sha: str,
        pr_number: int,
        pr_url: str,
        post_push_task: str,
        on_progress: Callable[[dict[str, Any]], None],
    ) -> tuple[list[str], str, list[str], dict[str, int]]:
        """Run optional post-push shell hook, Phase-2 agent task, and auto-comment on clean HEAD."""
        extra_lines: list[str] = []
        section_md = ""
        sessions: list[str] = []
        tok = {"input": 0, "output": 0, "total": 0}

        if job.repo_cfg.post_push_cmd and not job.cancel_event.is_set():
            hook_env = dict(os.environ)
            hook_env.update(
                {
                    "CODING_BOT_REPO_SLUG": job.repo_cfg.slug,
                    "CODING_BOT_ISSUE_NUMBER": str(issue.number),
                    "CODING_BOT_PR_NUMBER": str(pr_number) if pr_number else "",
                    "CODING_BOT_PR_URL": pr_url,
                    "CODING_BOT_BRANCH": target_branch,
                    "CODING_BOT_HEAD_SHA": commit_sha,
                    "CODING_BOT_BASE_BRANCH": pr_base,
                    "CODING_BOT_MODE": effective_mode,
                    "CODING_BOT_WORKTREE": str(worktree_path),
                    "CODING_BOT_TEA_LOGIN": job.provider_cfg.tea_login,
                }
            )
            try:
                proc = subprocess.run(
                    job.repo_cfg.post_push_cmd,
                    shell=True,
                    cwd=str(worktree_path),
                    env=hook_env,
                    capture_output=True,
                    text=True,
                    timeout=job.repo_cfg.post_push_timeout_sec,
                    check=False,
                )
                if proc.returncode == 0:
                    tail = (proc.stdout or "").strip().splitlines()[-1:] or ["ok"]
                    extra_lines.append(f"- **Post-Push Hook**: ✅ passed (`{tail[0][:120]}`)")
                else:
                    err_snip = (proc.stderr or proc.stdout or "").strip()[:240]
                    logger.warning(
                        "Post-push hook failed for %s (exit %d): %s",
                        job.job_id,
                        proc.returncode,
                        err_snip,
                    )
                    extra_lines.append(
                        f"- **Post-Push Hook**: ⚠️ exited {proc.returncode} (`{err_snip}`)"
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("Post-push hook error for %s: %s", job.job_id, exc)
                extra_lines.append(f"- **Post-Push Hook**: ⚠️ error (`{exc}`)")

        if post_push_task and not job.cancel_event.is_set():
            tea_hint = (
                f"\n- Configured `tea` CLI login: `{job.provider_cfg.tea_login}`"
                if job.provider_cfg.tea_login
                else ""
            )
            target_desc = (
                f"PR #{pr_number} ({pr_url})" if pr_number else f"Issue #{issue.number}"
            )
            p2_prompt = (
                "## Phase-2 Post-Push Task (Clean Pushed Worktree)\n\n"
                "The daemon has ALREADY committed and pushed Phase-1 changes. "
                "Your current working directory is CLEAN and checked out at the exact pushed HEAD.\n\n"
                f"- Repository: `{job.repo_cfg.slug}`\n"
                f"- Target: {target_desc}\n"
                f"- Pushed Branch: `{target_branch}`\n"
                f"- Pushed HEAD SHA: `{commit_sha}`\n"
                f"- Base Branch: `{pr_base}`{tea_hint}\n\n"
                "### Rules\n"
                "1. Execute ONLY the requested post-push steps below (e.g., generating/uploading "
                "commit-bound review evidence, updating the PR description, or posting CI trigger comments).\n"
                "2. Do NOT modify tracked source files or run `git commit` / `git push`.\n"
                "3. Clean up any temporary files you create before finishing.\n"
                "4. Report exact commands run and verified results concisely in Chinese.\n\n"
                f"### Requested Post-Push Task\n{post_push_task}\n"
            )
            try:
                p2_res = self._run_agent_with_slot(
                    runner,
                    job_id=f"{job.job_id}-postpush",
                    worktree_path=worktree_path,
                    prompt=p2_prompt,
                    mode=effective_mode,
                    model_id=job.cmd.model_id,
                    effort=job.cmd.effort,
                    timeout_sec=min(timeout_sec, 1200),
                    idle_timeout_sec=min(idle_timeout_sec, 600),
                    cancel_event=job.cancel_event,
                    extra_dirs=extra_dirs,
                    skip_permissions=skip_permissions,
                    on_progress=on_progress,
                )
                tok["input"] += p2_res.input_tokens
                tok["output"] += p2_res.output_tokens
                tok["total"] += p2_res.total_tokens
                if p2_res.session_id:
                    sessions.append(p2_res.session_id)
                if p2_res.success:
                    extra_lines.append("- **Post-Push Task**: ✅ completed")
                    if p2_res.text:
                        section_md = f"### Post-Push 执行结果\n\n{p2_res.text.strip()}"
                else:
                    extra_lines.append(
                        f"- **Post-Push Task**: ⚠️ failed (`{p2_res.error_message[:200]}`)"
                    )
            except Exception as exc:
                logger.warning("Post-push agent task failed for %s: %s", job.job_id, exc)
                extra_lines.append(f"- **Post-Push Task**: ⚠️ error (`{str(exc)[:200]}`)")

        if job.repo_cfg.post_push_comment and pr_number > 0 and not job.cancel_event.is_set():
            try:
                cid = job.provider.post_comment(
                    job.repo_cfg.slug, pr_number, job.repo_cfg.post_push_comment
                )
                extra_lines.append(
                    f"- **Post-Push Comment**: ✅ posted `{job.repo_cfg.post_push_comment}` (#{cid})"
                )
            except Exception as exc:
                logger.warning(
                    "Post-push comment failed for %s PR #%d: %s", job.job_id, pr_number, exc
                )
                extra_lines.append(f"- **Post-Push Comment**: ⚠️ failed (`{str(exc)[:180]}`)")

        return extra_lines, section_md, sessions, tok

    def drain_queues(self) -> None:
        """Block until all currently submitted jobs finish."""
        while True:
            with self._futures_lock:
                snapshot = list(self._pending_futures)
            if not snapshot:
                break
            wait(snapshot)

    def _match_repo_by_name(self, token: str) -> RepoConfig | None:
        key = token.strip().lower()
        for r in self.config.repos:
            short_name = r.slug.rsplit("/", 1)[-1].lower()
            if key in (short_name, r.slug.lower(), r.repo_key.lower()):
                return r
        return None

    def handle_weixin_message(self, msg: WeixinMessage) -> str:
        """Backward-compatible wrapper routing WeChat DM into the unified channel handler."""
        return self.handle_channel_message(
            InboundMessage(
                channel="weixin",
                msg_id=msg.msg_id,
                user_id=msg.from_user_id,
                text=msg.text,
                reply_context=msg.context_token,
                raw=msg.raw,
            )
        )

    def handle_channel_message(self, msg: InboundMessage) -> str:
        """Process an inbound DM from any registered MessageChannel and return an immediate reply."""
        text = msg.text.strip()
        if not text:
            return ""
        # Strip optional trigger prefix if user typed `<trigger> ...` in DM.
        for trig in sorted(self.config.general.triggers, key=len, reverse=True):
            if text.lower().startswith(trig.lower()):
                text = text[len(trig) :].lstrip(" ,:：，\t")
                break

        tokens = text.split()
        if not tokens:
            return ""
        head = tokens[0].lower()
        bot_name = self.config.general.bot_name

        if head in ("help", "/help"):
            repo_names = ", ".join(r.slug.rsplit("/", 1)[-1] for r in self.config.repos)
            sample_repo = (
                self.config.repos[0].slug.rsplit("/", 1)[-1]
                if self.config.repos
                else "my-repo"
            )
            wx_cfg = self.config.weixin
            chat_tip = ""
            if wx_cfg is not None and wx_cfg.chat_enabled:
                chat_tip = (
                    "\n7. new / 重置 — 清空自由对话上下文\n"
                    "8. 直接发送自然语言 — 只读查询本地仓库/代码（仅限本人，不改文件）"
                )
            return (
                f"📖 {bot_name} 指令帮助\n"
                f"可用仓库：{repo_names}\n\n"
                "1. status — 查看运行中与最近任务\n"
                "2. board / 看板 [天数] — 查看任务看板、PR 合入状态与 CI/Review 卡点\n"
                "3. inbox / 消息 [条数] — 查看最近精选提醒（评论/Review/CI）\n"
                "4. sessions / 会话 [pr] [open] [机器名] [条数] — 查看 PR/分支会话台账（零 Token）\n"
                "5. digest / 汇总 / 日报 [open|merged] [仓库] [机器名] — 查看今日已合入可清理清单与待处理 PR 续跑指令\n"
                "6. usage — 查看今日 Token 与订阅余量\n"
                "7. cancel [仓库] #<编号> — 取消任务\n"
                "8. <仓库> #<编号> [mode] [说明] — 触发 Gitea/GitHub 任务"
                f"{chat_tip}\n\n"
                "示例：\n"
                f"- {sample_repo} #123 ask 分析一下原因\n"
                f"- {sample_repo} #456 review deep\n"
                f"- {sample_repo} #456 resume"
            )

        if head in ("inbox", "/inbox", "消息", "动态"):
            limit = 10
            if len(tokens) >= 2 and tokens[1].isdigit():
                limit = max(1, min(int(tokens[1]), 30))
            if self.inbox_watcher is None:
                return "📭 精选消息监听（[inbox]）尚未在 config.toml 中启用。"
            rows = self.store.list_recent_inbox_events(limit=limit, only_notified=True)
            return format_inbox_history_text(rows, bot_name=bot_name)

        if head in ("sessions", "/sessions", "会话", "台账"):
            limit = 10
            pr_only = False
            open_only = False
            host_filter = ""
            for tok in tokens[1:]:
                low = tok.lower()
                if low in ("pr", "prs", "--prs"):
                    pr_only = True
                elif low in ("open", "--open", "进行中", "未合入"):
                    pr_only = True
                    open_only = True
                elif tok.isdigit():
                    limit = max(1, min(int(tok), 30))
                elif not host_filter:
                    host_filter = tok
            items = self.session_ledger.list_branches(
                host_id=host_filter,
                pr_only=pr_only,
                open_only=open_only,
                limit=limit,
            )
            return format_sessions_text(items)

        if head in ("digest", "/digest", "汇总", "日报"):
            state_filter = "all"
            repo_filter = ""
            host_filter = ""
            configured_repos = {
                r.slug.lower(): r.slug for r in self.config.repos
            }
            configured_shorts = {
                r.slug.rsplit("/", 1)[-1].lower(): r.slug for r in self.config.repos
            }
            for tok in tokens[1:]:
                low = tok.lower()
                if low in ("open", "--open", "进行中", "未合入"):
                    state_filter = "open"
                elif low in ("merged", "--merged", "已合入", "合入"):
                    state_filter = "merged"
                elif low in ("all", "全部"):
                    state_filter = "all"
                elif low.startswith("repo="):
                    repo_filter = tok.split("=", 1)[1].strip()
                elif low.startswith("host="):
                    host_filter = tok.split("=", 1)[1].strip()
                elif not repo_filter and low in configured_repos:
                    repo_filter = configured_repos[low]
                elif not repo_filter and low in configured_shorts:
                    repo_filter = configured_shorts[low]
                elif not host_filter:
                    host_filter = tok
            watcher = self.inbox_watcher or InboxWatcher(
                config=self.config,
                store=self.store,
                providers={},
                notifier=self.notifier,
                session_ledger=self.session_ledger,
            )
            return watcher.build_daily_digest(
                host_id=host_filter,
                state=state_filter,
                repo_slug=repo_filter,
            )

        if head in ("new", "/new", "reset", "/reset", "重置", "新对话"):
            return self._reset_channel_chat_session(msg.channel, msg.user_id)

        if head in ("board", "/board", "看板"):
            days = 7
            if len(tokens) >= 2 and tokens[1].isdigit():
                days = max(0, min(int(tokens[1]), 90))
            snap = self.board.get_snapshot(days=days)
            return format_board_text(snap, max_per_bucket=6)

        if head in ("usage", "/usage"):
            agy_cfg = self.config.agents.get("agy")
            agy_bin = agy_cfg.bin if agy_cfg else "agy"
            report = self._quota_fetcher(agy_bin)
            daily = self.store.get_daily_usage()
            return format_quota_markdown(
                report,
                daily,
                max_daily_jobs=self.config.general.max_daily_jobs,
                max_daily_tokens=self.config.general.max_daily_tokens,
                warn_threshold_pct=self.config.general.quota_warn_threshold_pct,
            )

        if head in ("status", "/status"):
            daily = self.store.get_daily_usage()
            lines = [
                f"📊 {bot_name} 状态",
                f"今日任务：{daily['jobs']} | Tokens：{daily['total_tokens']:,}",
            ]
            for r in self.config.repos:
                active = self.store.get_active_tasks(r.repo_key)
                recent = self.store.get_recent_tasks(r.repo_key, limit=3)
                short = r.slug.rsplit("/", 1)[-1]
                lines.append(f"\n[{short}] 活跃：{len(active)}")
                for t in active:
                    lines.append(f"  - {t.job_id} #{t.issue_number} ({t.mode}, {t.status})")
                for t in recent[:2]:
                    lines.append(f"  · {t.job_id} #{t.issue_number} ({t.mode}, {t.status})")
            return "\n".join(lines)

        if head == "cancel":
            target_repo: RepoConfig | None = None
            issue_num = 0
            for tok in tokens[1:]:
                clean_num = tok.lstrip("#")
                if clean_num.isdigit():
                    issue_num = int(clean_num)
                else:
                    matched = self._match_repo_by_name(tok)
                    if matched is not None:
                        target_repo = matched
            if issue_num <= 0:
                sample_repo = (
                    self.config.repos[0].slug.rsplit("/", 1)[-1]
                    if self.config.repos
                    else "my-repo"
                )
                return f"用法：cancel [仓库名] #<编号>（例如 cancel {sample_repo} #123）"
            repos_to_cancel = [target_repo] if target_repo else list(self.config.repos)
            total = sum(self._cancel_issue_jobs(r.repo_key, issue_num) for r in repos_to_cancel)
            return (
                f"🛑 已向 #{issue_num} 的 {total} 个任务发送取消信号。"
                if total > 0
                else f"#{issue_num} 当前没有运行中或排队的任务。"
            )

        # Repo command: `<repo> #<num> [rest...]`
        repo_cfg = self._match_repo_by_name(tokens[0])
        if repo_cfg is None or len(tokens) < 2 or not tokens[1].lstrip("#").isdigit():
            wx_cfg = self.config.weixin
            if wx_cfg is not None and wx_cfg.chat_enabled:
                return self._dispatch_channel_chat(msg, text)
            repo_names = ", ".join(r.slug.rsplit("/", 1)[-1] for r in self.config.repos)
            return (
                f"未识别指令。发 `help` 查看用法，或按 `<仓库> #<编号> <指令>` 发送"
                f"（可用仓库：{repo_names}）。"
            )

        issue_num = int(tokens[1].lstrip("#"))
        rest = text.split(None, 2)[2] if len(tokens) >= 3 else ""
        provider_cfg = self.config.providers[repo_cfg.provider]
        provider = self._providers[repo_cfg.provider]
        trigger = self.config.general.triggers[0]
        synthetic_body = f"{trigger} {rest}".strip()
        synthetic_comment = Comment(
            id=f"{msg.channel}-{msg.msg_id}",
            author=provider_cfg.allowed_users[0],
            body=synthetic_body,
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
            issue_number=issue_num,
        )
        try:
            cmd = parse_comment(synthetic_comment, self.config, repo_cfg, provider_cfg)
        except CommandParseError as exc:
            return f"❌ 指令解析失败：{exc}"
        if cmd is None or cmd.is_control:
            return "❌ 无法解析该指令，请发送 `help` 查看示例。"

        budget_err = self._check_daily_budget()
        if budget_err:
            return f"⚠️ {budget_err}"

        effective_mode = cmd.mode
        resume_session_id = ""
        if cmd.mode == "resume":
            prev_task, sid_or_err = self._resolve_resume_target(
                repo_cfg.repo_key, issue_num, cmd.resume_job_id
            )
            if prev_task is None:
                return f"❌ 续跑失败：{sid_or_err}"
            effective_mode = prev_task.mode
            resume_session_id = sid_or_err

        job_id = f"job-{uuid.uuid4().hex[:10]}"
        placeholder = render_placeholder(
            self.config.general.reply_marker,
            cmd,
            "已由微信指令接入队列，正在准备隔离工作区...",
            bot_name=bot_name,
        )
        reply_id = provider.post_comment(repo_cfg.slug, issue_num, placeholder)
        self.store.create_task(
            TaskRecord(
                job_id=job_id,
                repo_key=repo_cfg.repo_key,
                issue_number=issue_num,
                comment_id=synthetic_comment.id,
                mode=effective_mode,
                backend=cmd.backend,
                model_id=cmd.model_id,
                effort=cmd.effort,
                status="queued",
                reply_comment_id=reply_id,
                session_id=resume_session_id or None,
            )
        )
        cancel_ev = threading.Event()
        self._register_cancel(repo_cfg.repo_key, issue_num, cancel_ev)
        self._submit_job(
            _QueuedJob(
                job_id=job_id,
                repo_cfg=repo_cfg,
                provider_cfg=provider_cfg,
                provider=provider,
                token=self._tokens[repo_cfg.provider],
                comment=synthetic_comment,
                cmd=cmd,
                reply_comment_id=reply_id,
                cancel_event=cancel_ev,
                effective_mode=effective_mode,
                resume_session_id=resume_session_id,
            )
        )
        return (
            f"🧪 {bot_name}已接单\n"
            f"仓库：{repo_cfg.slug} #{issue_num}\n"
            f"任务：{job_id} | 模式：{effective_mode}\n"
            f"模型：{cmd.backend}/{cmd.model_id}"
        )

    def _channel_chat_kv_key(self, channel: str, user_id: str) -> str:
        if channel == "weixin":
            return f"weixin_chat_session:{user_id}"
        return f"channel_chat_session:{channel}:{user_id}"

    def _reset_channel_chat_session(self, channel: str, user_id: str) -> str:
        key = self._channel_chat_kv_key(channel, user_id)
        existing = self.store.get_kv(key)
        self.store.delete_kv(key)
        if existing and existing[0]:
            wx_cfg = self.config.weixin
            backend = wx_cfg.chat_backend if wx_cfg is not None else "agy"
            try:
                self.cleaner._cleanup_cli_session(backend, existing[0])
            except Exception:
                logger.debug("Ignored error cleaning old channel chat session %s", existing[0])
            return "🧹 已开启新对话，旧上下文已清空。"
        return "🧹 当前已是全新对话。"

    def _dispatch_channel_chat(self, msg: InboundMessage, text: str) -> str:
        wx_cfg = self.config.weixin
        assert wx_cfg is not None
        budget_err = self._check_daily_budget()
        if budget_err:
            return f"⚠️ {budget_err}"

        backend = wx_cfg.chat_backend
        agent_cfg = self.config.agents.get(backend)
        if (
            backend == "claude"
            or (agent_cfg is not None and agent_cfg.effective_type == "claude")
        ) and not (agent_cfg is not None and (agent_cfg.api_key_env or agent_cfg.api_key_keychain)):
            return "⚠️ 为符合厂商订阅政策，微信自由对话模式不支持绑定 Claude 订阅，请使用 agy 或按量 API Key 后端。"
        if backend not in self._runners:
            return f"❌ 自由对话后端 `{backend}` 未在 config.toml 的 [agents] 中配置。"

        if self._executor is None:
            return self._execute_channel_chat(msg, text, push_via_channel=False)

        fut = self._executor.submit(self._execute_channel_chat_bg, msg, text)
        with self._futures_lock:
            self._pending_futures.add(fut)
        fut.add_done_callback(self._on_future_done)
        return "💭 收到，正在查询（只读模式），完成后直接回复你..."

    def _execute_channel_chat_bg(self, msg: InboundMessage, text: str) -> None:
        self._execute_channel_chat(msg, text, push_via_channel=True)

    def _execute_channel_chat(
        self, msg: InboundMessage, text: str, *, push_via_channel: bool
    ) -> str:
        wx_cfg = self.config.weixin
        assert wx_cfg is not None
        backend = wx_cfg.chat_backend
        agent_cfg = self.config.agents[backend]
        runner = self._runners[backend]
        raw_model = wx_cfg.chat_model or agent_cfg.default_model
        model_id = agent_cfg.model_aliases.get(raw_model, raw_model)
        effort = wx_cfg.chat_effort or "medium"
        bot_name = self.config.general.bot_name

        chat_lock = self._get_weixin_chat_lock(f"{msg.channel}:{msg.user_id}")
        with chat_lock:
            kv_key = self._channel_chat_kv_key(msg.channel, msg.user_id)
            resume_sid = ""
            saved = self.store.get_kv(kv_key)
            if saved is not None:
                old_sid, updated_iso = saved
                expired = False
                if wx_cfg.chat_session_ttl_hours > 0 and updated_iso:
                    norm = updated_iso.strip()
                    if norm.endswith("Z"):
                        norm = norm[:-1] + "+00:00"
                    try:
                        updated_dt = datetime.fromisoformat(norm)
                        if updated_dt.tzinfo is None:
                            updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                        age = datetime.now(timezone.utc) - updated_dt.astimezone(timezone.utc)
                        if age > timedelta(hours=wx_cfg.chat_session_ttl_hours):
                            expired = True
                    except ValueError:
                        pass
                if expired:
                    self.store.delete_kv(kv_key)
                    if old_sid:
                        try:
                            self.cleaner._cleanup_cli_session(backend, old_sid)
                        except Exception:
                            logger.debug("Ignored error cleaning expired channel chat session %s", old_sid)
                else:
                    resume_sid = old_sid

            chat_cwd = self.config.general.work_root / "weixin-chat"
            chat_cwd.mkdir(parents=True, exist_ok=True)
            workspace_repos = discover_workspace_repos(self.config.general.workspace_roots)
            extra_dirs = tuple(r for r in self.config.general.workspace_roots if r.is_dir())

            if resume_sid:
                prompt = text
            else:
                ws_catalog = format_workspace_catalog(workspace_repos, write_mode=False)
                prompt_parts = [
                    f"You are {bot_name}, assisting your owner directly over IM DM ({msg.channel}).",
                    "Hard constraints:",
                    "- You are running in STRICT READ-ONLY sandbox mode. NEVER create, edit, delete, stage, or commit files.",
                    "- Keep responses concise, structured, and easy to read on a mobile screen.",
                    "- Reply in the same language as the user (default Simplified Chinese).",
                    "- If the user asks for code edits or opening a PR, explain briefly that direct chat is read-only and give the exact `<repo> #<issue> fix ...` command they can send.",
                ]
                if ws_catalog:
                    prompt_parts.append("\n" + ws_catalog)
                prompt_parts.append("\n## User Message\n" + text)
                prompt = "\n".join(prompt_parts)

            job_id = f"wxchat-{uuid.uuid4().hex[:10]}"
            self.store.create_task(
                TaskRecord(
                    job_id=job_id,
                    repo_key="weixin:chat",
                    issue_number=0,
                    comment_id=f"{msg.channel}-{msg.msg_id}",
                    mode="ask",
                    backend=backend,
                    model_id=model_id,
                    effort=effort,
                    status="running",
                    session_id=resume_sid or None,
                )
            )
            try:
                res = self._run_agent_with_slot(
                    runner,
                    job_id=job_id,
                    worktree_path=chat_cwd,
                    prompt=prompt,
                    mode="ask",
                    model_id=model_id,
                    effort=effort,
                    timeout_sec=wx_cfg.chat_timeout_sec,
                    idle_timeout_sec=min(self.config.general.idle_timeout_sec, wx_cfg.chat_timeout_sec),
                    cancel_event=self._stop_event,
                    extra_dirs=extra_dirs,
                    skip_permissions=False,
                    resume_session_id=resume_sid,
                )
                if res.success:
                    new_sid = res.session_id or resume_sid
                    if new_sid:
                        self.store.set_kv(kv_key, new_sid)
                    self.store.update_task(
                        job_id,
                        status="succeeded",
                        session_id=new_sid or None,
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        total_tokens=res.total_tokens,
                    )
                    reply = (res.text or "（无输出）").strip()
                else:
                    if resume_sid:
                        self.store.delete_kv(kv_key)
                    self.store.update_task(
                        job_id,
                        status="failed",
                        error=res.error_message,
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        total_tokens=res.total_tokens,
                    )
                    reply = f"❌ 查询失败：{res.error_message[:300]}"
            except Exception as exc:
                logger.exception("Channel natural-language chat %s failed: %s", job_id, exc)
                self.store.update_task(job_id, status="failed", error=str(exc))
                reply = f"❌ 查询异常：{str(exc)[:300]}"

            if push_via_channel:
                ch = self._channels_by_name.get(msg.channel)
                if ch is not None:
                    ch.send_reply(msg.user_id, reply, msg.reply_context)
            return reply

    def request_stop(self) -> None:
        """Signal the polling loop to exit cleanly (safe to call from signal handlers)."""
        self._stop_event.set()

    def stop(self) -> None:
        """Stop polling, messaging channels, worker pool, and store (idempotent)."""
        self._stop_event.set()
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        for ch in self.channels:
            try:
                ch.stop()
            except Exception as exc:
                logger.warning("Failed to stop channel '%s': %s", ch.name, exc)
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=False)
            self._executor = None
        try:
            self.session_ledger.close()
        except Exception:
            pass
        self.store.close()

    def run_forever(self) -> None:
        """Run the 24/7 polling loop, messaging channels, periodic quota checks, and lifecycle GC."""
        logger.info(
            "coding-bot started watching %d repo(s) (max_concurrent_jobs=%d, max_write=%d)",
            len(self.config.repos),
            self.config.general.max_concurrent_jobs,
            self.config.general.max_concurrent_write_jobs,
        )
        for ch in self.channels:
            try:
                ch.start(self.handle_channel_message)
            except Exception as exc:
                logger.warning("Failed to start channel '%s': %s", ch.name, exc)
        try:
            self.cleaner.cleanup_startup_orphans()
        except Exception as exc:
            logger.exception("Startup orphan cleanup failed: %s", exc)
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                for repo_cfg in self.config.repos:
                    if self._stop_event.is_set():
                        break
                    interval = (
                        repo_cfg.poll_interval_sec or self.config.general.poll_interval_sec
                    )
                    last = self._last_polled.get(repo_cfg.repo_key, 0.0)
                    if now - last >= interval:
                        self._last_polled[repo_cfg.repo_key] = now
                        try:
                            self._poll_repo(repo_cfg)
                        except Exception as exc:
                            logger.exception("Poll error for %s: %s", repo_cfg.repo_key, exc)

                if self._stop_event.is_set():
                    break

                if (
                    self.inbox_watcher is not None
                    and self.config.inbox is not None
                    and (now - self._last_inbox_poll) >= self.config.inbox.poll_interval_sec
                ):
                    self._last_inbox_poll = now
                    try:
                        self.inbox_watcher.poll_once()
                    except Exception as exc:
                        logger.exception("Inbox poll error: %s", exc)
                    if not self._stop_event.is_set() and self.config.inbox.daily_digest_time:
                        try:
                            self.inbox_watcher.maybe_send_daily_digest()
                        except Exception as exc:
                            logger.exception("Daily digest error: %s", exc)

                if self._stop_event.is_set():
                    break

                if now - self._last_gc >= self.config.general.gc_interval_sec:
                    self._last_gc = now
                    try:
                        stats = self.cleaner.run_gc_pass()
                        if stats["tasks_cleaned"] or stats["logs_deleted"]:
                            logger.info("Lifecycle GC completed: %s", stats)
                    except Exception as exc:
                        logger.exception("Lifecycle GC error: %s", exc)

                if self._stop_event.is_set():
                    break

                if (
                    self.config.general.quota_warn_threshold_pct > 0
                    and (now - self._last_quota_check) >= self.config.general.quota_check_interval_sec
                ):
                    self._last_quota_check = now
                    try:
                        self.check_quota_and_notify()
                    except Exception as exc:
                        logger.exception("Quota check error: %s", exc)

                self._stop_event.wait(1.0)
        finally:
            self.stop()
