"""Out-of-band progress & alert notifiers (Telegram live cards + generic webhook)."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from coding_bot.config import (
    ConfigError,
    NotificationsConfig,
    TelegramNotificationConfig,
    WebhookNotificationConfig,
    resolve_secret,
)
from coding_bot.models import ForgeEvent

logger = logging.getLogger("coding_bot.notifier")

FORGE_EVENT_LABELS: dict[str, str] = {
    "mention": "💬 [@提及]",
    "comment": "💬 [新评论]",
    "review_approved": "✅ [Review 通过]",
    "review_changes": "🔴 [Review 要求修改]",
    "review_comment": "📝 [PR Review 意见]",
    "review_requested": "👀 [邀请你 Review]",
    "approval_blocked": "👀 [待审批]",
    "ci_failed": "❌ [CI 失败]",
    "ci_passed": "✅ [CI 全部通过]",
    "pr_merged": "🎉 [PR 已合入]",
    "pr_closed": "🔒 [PR 已关闭]",
    "daily_digest": "📊 [每日 PR 汇总]",
}


def format_forge_event_text(event: ForgeEvent) -> str:
    """Render a ForgeEvent as a concise, mobile-friendly notification card."""
    if event.event_type == "daily_digest" and event.summary:
        return event.summary
    label = FORGE_EVENT_LABELS.get(event.event_type, f"🔔 [{event.event_type}]")
    repo_short = event.repo_slug.rsplit("/", 1)[-1] if event.repo_slug else ""
    if event.issue_number > 0 and repo_short:
        header = f"{label} {repo_short} #{event.issue_number}"
    elif repo_short:
        header = f"{label} {repo_short}"
    else:
        header = label
    lines = [header]
    if event.item_title:
        title_s = event.item_title[:80] + ("…" if len(event.item_title) > 80 else "")
        lines.append(f"标题：{title_s}")
    if event.author:
        role_label = (
            "审核人"
            if event.event_type in ("review_approved", "review_changes", "review_comment")
            else "作者"
        )
        lines.append(f"{role_label}：@{event.author}")
    if event.summary:
        lines.append(event.summary)
    for detail in event.details:
        if detail:
            lines.append(detail)
    if event.html_url:
        lines.append(f"链接：{event.html_url}")
    if event.action_hint:
        lines.append(f"快捷指令：{event.action_hint}")
    return "\n".join(lines)


def format_compact_event_line(
    event: ForgeEvent,
    *,
    host_id: str = "",
    timestamp: str = "",
) -> str:
    """Render a concise single-line alert suitable for terminal streams and tmux panes."""
    repo_short = event.repo_slug.rsplit("/", 1)[-1] if event.repo_slug else "repo"
    ref = f"{repo_short} #{event.issue_number}" if event.issue_number > 0 else repo_short
    status_tag = {
        "pr_merged": "merged",
        "pr_closed": "closed",
        "ci_failed": "ci_failed",
        "ci_passed": "ci_passed",
        "approval_blocked": "approval",
        "review_changes": "changes_requested",
        "review_approved": "approved",
        "review_comment": "review",
        "mention": "mention",
    }.get(event.event_type, event.event_type)
    parts: list[str] = []
    if timestamp:
        parts.append(f"[{timestamp}]")
    parts.append(ref)
    parts.append(status_tag)
    if host_id:
        parts.append(host_id)
    summary_first = (event.summary or "").strip().splitlines()[0] if event.summary else ""
    if summary_first and summary_first != f"{ref} {status_tag} {host_id}".strip():
        parts.append("— " + summary_first[:80])
    return " ".join(parts)


@dataclass(frozen=True)
class ProgressSnapshot:
    """Point-in-time execution status for out-of-band live status cards."""

    job_id: str
    bot_name: str
    repo_slug: str
    issue_number: int
    mode: str
    backend: str
    model_id: str
    elapsed_sec: float = 0.0
    last_activity_age_sec: float = 0.0
    step_count: int = 0
    last_event: str = ""
    total_tokens: int = 0
    html_url: str = ""


def _fmt_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


class Notifier(ABC):
    """Abstract out-of-band notifier for live progress and terminal alerts."""

    @abstractmethod
    def on_job_started(self, snap: ProgressSnapshot) -> None:
        """Called when a job begins execution."""

    @abstractmethod
    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        """Called periodically while a job is actively streaming progress."""

    @abstractmethod
    def on_job_finished(
        self,
        snap: ProgressSnapshot,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> None:
        """Called when a job reaches a terminal state (succeeded/failed/cancelled)."""

    @abstractmethod
    def on_quota_warning(self, message: str) -> None:
        """Called when subscription quota drops below warning threshold."""

    def on_forge_event(self, event: ForgeEvent) -> None:
        """Called when a high-signal forge inbox event (comment/review/CI) occurs."""
        return None


class NullNotifier(Notifier):
    """No-op notifier used when no out-of-band notification channel is configured."""

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_finished(
        self,
        snap: ProgressSnapshot,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> None:
        return None

    def on_quota_warning(self, message: str) -> None:
        return None


class CompositeNotifier(Notifier):
    """Fans out notifications to multiple backends without letting errors propagate."""

    def __init__(self, notifiers: list[Notifier]) -> None:
        self._notifiers = list(notifiers)

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        for n in self._notifiers:
            try:
                n.on_job_started(snap)
            except Exception as exc:
                logger.warning("Notifier %s on_job_started failed: %s", type(n).__name__, exc)

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        for n in self._notifiers:
            try:
                n.on_job_progress(snap)
            except Exception as exc:
                logger.warning("Notifier %s on_job_progress failed: %s", type(n).__name__, exc)

    def on_job_finished(
        self,
        snap: ProgressSnapshot,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> None:
        for n in self._notifiers:
            try:
                n.on_job_finished(
                    snap,
                    status=status,
                    summary=summary,
                    error=error,
                    patch_path=patch_path,
                    pr_url=pr_url,
                )
            except Exception as exc:
                logger.warning("Notifier %s on_job_finished failed: %s", type(n).__name__, exc)

    def on_quota_warning(self, message: str) -> None:
        for n in self._notifiers:
            try:
                n.on_quota_warning(message)
            except Exception as exc:
                logger.warning("Notifier %s on_quota_warning failed: %s", type(n).__name__, exc)

    def on_forge_event(self, event: ForgeEvent) -> None:
        for n in self._notifiers:
            try:
                n.on_forge_event(event)
            except Exception as exc:
                logger.warning("Notifier %s on_forge_event failed: %s", type(n).__name__, exc)


class TelegramNotifier(Notifier):
    """Sends a silent live status card edited in place, plus audible alerts on finish/error/quota."""

    def __init__(
        self,
        cfg: TelegramNotificationConfig,
        bot_token: str,
        *,
        progress_interval_sec: int = 45,
        timeout_sec: int = 15,
    ) -> None:
        self.cfg = cfg
        self._token = bot_token
        self.progress_interval_sec = progress_interval_sec
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._message_ids: dict[str, int] = {}
        self._last_edit_ts: dict[str, float] = {}

    def _api_call(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        url = f"{self.cfg.api_base_url}/bot{self._token}/{method}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "coding-bot/0.2"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else None
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, OSError) as exc:
            logger.warning("Telegram API %s failed: %s", method, exc)
            return None

    @staticmethod
    def _render_card(
        snap: ProgressSnapshot,
        *,
        header: str,
        detail: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> str:
        lines = [
            f"{header} [{snap.bot_name}]",
            f"Repo: {snap.repo_slug} #{snap.issue_number}",
            f"Job: {snap.job_id} | Mode: {snap.mode}",
            f"Model: {snap.backend}/{snap.model_id}",
            f"Elapsed: {_fmt_duration(snap.elapsed_sec)}"
            + (f" | Steps: {snap.step_count}" if snap.step_count else "")
            + (f" | Tokens: {snap.total_tokens:,}" if snap.total_tokens else ""),
        ]
        if snap.last_event:
            lines.append(f"Activity: {snap.last_event[:160]}")
        if detail:
            lines.append(f"Detail: {detail[:350]}")
        if patch_path:
            lines.append(f"Saved patch: {patch_path}")
        if pr_url:
            lines.append(f"PR: {pr_url}")
        elif snap.html_url:
            lines.append(f"Link: {snap.html_url}")
        return "\n".join(lines)

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        text = self._render_card(snap, header="🚀 Running")
        res = self._api_call(
            "sendMessage",
            {
                "chat_id": self.cfg.chat_id,
                "text": text,
                "disable_notification": self.cfg.silent_progress,
                "disable_web_page_preview": True,
            },
        )
        msg_id = (res or {}).get("result", {}).get("message_id")
        if isinstance(msg_id, int):
            with self._lock:
                self._message_ids[snap.job_id] = msg_id
                self._last_edit_ts[snap.job_id] = time.monotonic()

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        now = time.monotonic()
        with self._lock:
            msg_id = self._message_ids.get(snap.job_id)
            last_ts = self._last_edit_ts.get(snap.job_id, 0.0)
            if msg_id is None or (now - last_ts) < self.progress_interval_sec:
                return
            self._last_edit_ts[snap.job_id] = now

        text = self._render_card(snap, header="⏳ Working")
        self._api_call(
            "editMessageText",
            {
                "chat_id": self.cfg.chat_id,
                "message_id": msg_id,
                "text": text,
                "disable_web_page_preview": True,
            },
        )

    def on_job_finished(
        self,
        snap: ProgressSnapshot,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> None:
        icon = {"succeeded": "✅ Done", "cancelled": "🛑 Cancelled"}.get(status, "❌ Failed")
        detail = error if error else summary
        text = self._render_card(
            snap,
            header=icon,
            detail=detail,
            patch_path=patch_path,
            pr_url=pr_url,
        )
        with self._lock:
            msg_id = self._message_ids.pop(snap.job_id, None)
            self._last_edit_ts.pop(snap.job_id, None)

        if msg_id is not None:
            self._api_call(
                "editMessageText",
                {
                    "chat_id": self.cfg.chat_id,
                    "message_id": msg_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            if self.cfg.silent_progress:
                # Send a short audible ping so the user knows the long job finished/failed.
                ping = (
                    f"{icon} [{snap.repo_slug} #{snap.issue_number}] `{snap.job_id}` "
                    f"({_fmt_duration(snap.elapsed_sec)})"
                )
                if pr_url:
                    ping += f"\n{pr_url}"
                elif snap.html_url:
                    ping += f"\n{snap.html_url}"
                if error:
                    ping += f"\nError: {error[:200]}"
                if patch_path:
                    ping += f"\nPatch saved: {patch_path}"
                self._api_call(
                    "sendMessage",
                    {
                        "chat_id": self.cfg.chat_id,
                        "text": ping,
                        "disable_notification": False,
                        "disable_web_page_preview": True,
                    },
                )
        else:
            self._api_call(
                "sendMessage",
                {
                    "chat_id": self.cfg.chat_id,
                    "text": text,
                    "disable_notification": False,
                    "disable_web_page_preview": True,
                },
            )

    def on_quota_warning(self, message: str) -> None:
        self._api_call(
            "sendMessage",
            {
                "chat_id": self.cfg.chat_id,
                "text": f"⚠️ Quota Warning\n\n{message}",
                "disable_notification": False,
                "disable_web_page_preview": True,
            },
        )

    def on_forge_event(self, event: ForgeEvent) -> None:
        self._api_call(
            "sendMessage",
            {
                "chat_id": self.cfg.chat_id,
                "text": format_forge_event_text(event),
                "disable_notification": False,
                "disable_web_page_preview": True,
            },
        )


class WebhookNotifier(Notifier):
    """Posts structured JSON event notifications to a generic HTTP webhook endpoint."""

    def __init__(
        self,
        cfg: WebhookNotificationConfig,
        *,
        progress_interval_sec: int = 45,
        timeout_sec: int = 10,
    ) -> None:
        self.cfg = cfg
        self.progress_interval_sec = progress_interval_sec
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._last_progress_ts: dict[str, float] = {}

    def _post(self, event: str, payload: dict[str, Any]) -> None:
        if event not in self.cfg.events:
            return
        body = json.dumps({"event": event, **payload}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.cfg.url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "coding-bot/0.2"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec):
                pass
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            logger.warning("Webhook notification (%s) failed: %s", event, exc)

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        self._post("started", snap.__dict__)

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        now = time.monotonic()
        with self._lock:
            last = self._last_progress_ts.get(snap.job_id, 0.0)
            if (now - last) < self.progress_interval_sec:
                return
            self._last_progress_ts[snap.job_id] = now
        self._post("progress", snap.__dict__)

    def on_job_finished(
        self,
        snap: ProgressSnapshot,
        *,
        status: str,
        summary: str = "",
        error: str = "",
        patch_path: str = "",
        pr_url: str = "",
    ) -> None:
        with self._lock:
            self._last_progress_ts.pop(snap.job_id, None)
        ev = "finished" if status == "succeeded" else "failed"
        self._post(
            ev,
            {
                **snap.__dict__,
                "status": status,
                "summary": summary[:300],
                "error": error[:300],
                "patch_path": patch_path,
                "pr_url": pr_url,
            },
        )

    def on_quota_warning(self, message: str) -> None:
        self._post("quota_warning", {"message": message})

    def on_forge_event(self, event: ForgeEvent) -> None:
        ev_name = event.event_type.lower()
        selected_event = ""
        if ev_name in self.cfg.events:
            selected_event = ev_name
        elif "forge_event" in self.cfg.events:
            selected_event = "forge_event"
        else:
            return
        self._post(
            selected_event,
            {
                "event_type": event.event_type,
                "repo_key": event.repo_key,
                "repo_slug": event.repo_slug,
                "issue_number": event.issue_number,
                "is_pr": event.is_pr,
                "item_title": event.item_title,
                "author": event.author,
                "summary": event.summary,
                "details": list(event.details),
                "html_url": event.html_url,
                "action_hint": event.action_hint,
                "text": format_forge_event_text(event),
            },
        )


def create_notifier(cfg: NotificationsConfig) -> Notifier:
    """Build a CompositeNotifier from NotificationsConfig (or NullNotifier if unconfigured)."""
    active: list[Notifier] = []
    if cfg.telegram is not None:
        try:
            token = resolve_secret(
                env_var=cfg.telegram.bot_token_env,
                keychain_service=cfg.telegram.bot_token_keychain,
                label="telegram bot",
            )
            active.append(
                TelegramNotifier(
                    cfg.telegram,
                    token,
                    progress_interval_sec=cfg.progress_interval_sec,
                )
            )
        except ConfigError as exc:
            logger.warning("Telegram notifier disabled: %s", exc)

    if cfg.webhook is not None:
        active.append(
            WebhookNotifier(cfg.webhook, progress_interval_sec=cfg.progress_interval_sec)
        )

    if cfg.welink is not None:
        from coding_bot.channels.welink import WeLinkNotifier, resolve_welink_webhook_url

        try:
            wl_url = resolve_welink_webhook_url(cfg.welink)
            active.append(
                WeLinkNotifier(
                    cfg.welink,
                    wl_url,
                    progress_interval_sec=cfg.progress_interval_sec,
                )
            )
        except ConfigError as exc:
            logger.warning("WeLink notifier disabled: %s", exc)

    if not active:
        return NullNotifier()
    if len(active) == 1:
        return active[0]
    return CompositeNotifier(active)
