"""Huawei WeLink Group Robot outbound notification channel plugin (zero external deps)."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

from coding_bot.channels.base import MessageChannel
from coding_bot.config import AppConfig, ConfigError, WeLinkNotificationConfig, resolve_secret
from coding_bot.models import ForgeEvent
from coding_bot.notifier import Notifier, ProgressSnapshot, format_forge_event_text

logger = logging.getLogger("coding_bot.channels.welink")


def resolve_welink_webhook_url(cfg: WeLinkNotificationConfig) -> str:
    """Resolve the WeLink Group Robot webhook URL from env/keychain or literal config."""
    if cfg.webhook_url_env or cfg.webhook_url_keychain:
        try:
            return resolve_secret(
                env_var=cfg.webhook_url_env,
                keychain_service=cfg.webhook_url_keychain,
                label="welink webhook",
            )
        except ConfigError:
            if cfg.webhook_url:
                return cfg.webhook_url
            raise
    if cfg.webhook_url:
        return cfg.webhook_url
    raise ConfigError("WeLink webhook URL is not configured")


def redact_webhook_url(url: str) -> str:
    """Redact query string tokens from a webhook URL for safe logging/diagnostics."""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except ValueError:
        pass
    return "<welink-webhook>"


def _split_chunks(text: str, max_chars: int = 2000) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    limit = max(200, max_chars)
    if len(clean) <= limit:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class WeLinkNotifier(Notifier):
    """Sends high-signal text cards to a Huawei WeLink Group Robot webhook."""

    def __init__(
        self,
        cfg: WeLinkNotificationConfig,
        webhook_url: str,
        *,
        progress_interval_sec: int = 45,
        timeout_sec: int = 10,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.cfg = cfg
        self.webhook_url = webhook_url
        self.progress_interval_sec = progress_interval_sec
        self.timeout_sec = timeout_sec
        self._urlopen = urlopen
        self._lock = threading.Lock()
        self._last_progress_ts: dict[str, float] = {}

    def _send_text(self, text: str) -> bool:
        chunks = _split_chunks(text, max_chars=self.cfg.max_chars)
        if not chunks:
            return False

        safe_target = redact_webhook_url(self.webhook_url)
        for chunk in chunks:
            payload = {
                "messageType": "text",
                "content": {"text": chunk},
                "timeStamp": int(time.time() * 1000),
                "uuid": uuid.uuid4().hex,
            }
            req = urllib.request.Request(
                self.webhook_url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "coding-bot/0.2",
                },
                method="POST",
            )
            try:
                with self._urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read().decode("utf-8", errors="replace").strip()
            except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
                logger.warning("WeLink webhook push to %s failed: %s", safe_target, exc)
                return False

            if raw:
                try:
                    body = json.loads(raw)
                except json.JSONDecodeError:
                    body = None
                if isinstance(body, dict):
                    code = body.get("code")
                    if code is None:
                        code = body.get("errcode")
                    if code is not None and str(code) not in ("0", "ok", "OK", ""):
                        msg = body.get("message") or body.get("errmsg") or body.get("msg") or ""
                        logger.warning(
                            "WeLink webhook (%s) returned error code=%s msg=%s",
                            safe_target,
                            code,
                            msg,
                        )
                        return False
        return True

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        if "started" not in self.cfg.events:
            return
        text = (
            f"🚀 [{snap.bot_name}] 开始处理 {snap.repo_slug} #{snap.issue_number}\n"
            f"任务：{snap.job_id} | 模式：{snap.mode} | 后端：{snap.backend}/{snap.model_id}"
        )
        if snap.html_url:
            text += f"\n链接：{snap.html_url}"
        self._send_text(text)

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        if "progress" not in self.cfg.events:
            return
        now = time.monotonic()
        with self._lock:
            last = self._last_progress_ts.get(snap.job_id, 0.0)
            if (now - last) < self.progress_interval_sec:
                return
            self._last_progress_ts[snap.job_id] = now
        lines = [
            f"⏳ [{snap.bot_name}] {snap.repo_slug} #{snap.issue_number} 执行中 ({int(snap.elapsed_sec)}s)",
            f"任务：{snap.job_id} | 步骤：{snap.step_count}",
        ]
        if snap.last_event:
            lines.append(f"当前：{snap.last_event[:120]}")
        self._send_text("\n".join(lines))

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
        if ev not in self.cfg.events:
            return
        icon = {"succeeded": "✅ 完成", "cancelled": "🛑 已取消"}.get(status, "❌ 失败")
        lines = [
            f"{icon} [{snap.bot_name}] {snap.repo_slug} #{snap.issue_number}",
            f"任务：{snap.job_id} | 模式：{snap.mode} | 耗时：{int(snap.elapsed_sec)}s",
        ]
        if snap.total_tokens:
            lines.append(f"Tokens：{snap.total_tokens:,}")
        if pr_url:
            lines.append(f"PR：{pr_url}")
        elif snap.html_url:
            lines.append(f"链接：{snap.html_url}")
        if error:
            lines.append(f"错误：{error[:240]}")
        elif summary:
            lines.append(f"摘要：{summary[:240]}")
        if patch_path:
            lines.append(f"补丁已备份：{patch_path}")
        self._send_text("\n".join(lines))

    def on_quota_warning(self, message: str) -> None:
        if "quota_warning" not in self.cfg.events:
            return
        self._send_text(f"⚠️ 订阅配额预警\n{message}")

    def on_forge_event(self, event: ForgeEvent) -> None:
        ev_name = event.event_type.lower()
        if ev_name not in self.cfg.events and "forge_event" not in self.cfg.events:
            return
        self._send_text(format_forge_event_text(event))


class WeLinkChannel(MessageChannel):
    """Outbound WeLink Group Robot notification channel."""

    name = "welink"

    def __init__(self, notifier: WeLinkNotifier) -> None:
        self._notifier = notifier

    def as_notifier(self) -> Notifier | None:
        return self._notifier


def build_welink_channel(config: AppConfig) -> MessageChannel | None:
    """Create a WeLinkChannel if `[notifications.welink]` is configured and URL resolves."""
    wl_cfg = config.notifications.welink
    if wl_cfg is None:
        return None
    try:
        url = resolve_welink_webhook_url(wl_cfg)
    except ConfigError as exc:
        logger.warning("WeLink channel disabled: %s", exc)
        return None
    return WeLinkChannel(
        WeLinkNotifier(
            wl_cfg,
            url,
            progress_interval_sec=config.notifications.progress_interval_sec,
        )
    )
