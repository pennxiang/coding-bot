"""Generic Bark iOS/macOS push notification channel plugin (zero external Python deps).

Supports both self-hosted local `bark-server` (e.g. `http://127.0.0.1:8080`) and standard Bark
endpoints, plus optional AES-128/192/256-CBC end-to-end encrypted push (`ciphertext` + `iv`)
via the system `openssl` binary so APNs relays never see plaintext notification contents.
"""

from __future__ import annotations

import json
import logging
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from coding_bot.channels.base import MessageChannel
from coding_bot.config import AppConfig, BarkNotificationConfig, ConfigError, resolve_secret
from coding_bot.models import ForgeEvent
from coding_bot.notifier import (
    FORGE_EVENT_LABELS,
    Notifier,
    ProgressSnapshot,
    format_forge_event_text,
)

logger = logging.getLogger("coding_bot.channels.bark")

_AES_CIPHERS_BY_KEY_LEN: dict[int, str] = {
    16: "-aes-128-cbc",
    24: "-aes-192-cbc",
    32: "-aes-256-cbc",
}

_TIME_SENSITIVE_FORGE_EVENTS = frozenset(
    {"ci_failed", "approval_blocked", "review_changes", "mention"}
)


def resolve_bark_device_key(cfg: BarkNotificationConfig) -> str:
    """Resolve the Bark device key from env/keychain or literal config."""
    if cfg.device_key_env or cfg.device_key_keychain:
        try:
            return resolve_secret(
                env_var=cfg.device_key_env,
                keychain_service=cfg.device_key_keychain,
                label="bark device_key",
            )
        except ConfigError:
            if cfg.device_key:
                return cfg.device_key
            raise
    if cfg.device_key:
        return cfg.device_key
    raise ConfigError("Bark device_key is not configured")


def resolve_bark_encryption_key(cfg: BarkNotificationConfig) -> bytes | None:
    """Resolve optional AES key bytes (16/24/32 UTF-8 bytes) for Bark end-to-end encryption."""
    if not cfg.encryption_key_env and not cfg.encryption_key_keychain:
        return None
    raw = resolve_secret(
        env_var=cfg.encryption_key_env,
        keychain_service=cfg.encryption_key_keychain,
        label="bark encryption_key",
    )
    key_bytes = raw.encode("utf-8")
    if len(key_bytes) not in _AES_CIPHERS_BY_KEY_LEN:
        raise ConfigError(
            "Bark encryption_key must be 16, 24, or 32 UTF-8 bytes "
            f"for AES-128/192/256-CBC (got {len(key_bytes)} bytes)"
        )
    return key_bytes


def redact_bark_server_url(server_url: str) -> str:
    """Return scheme://host[:port] for safe diagnostic logging."""
    try:
        parsed = urllib.parse.urlsplit(server_url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
    except ValueError:
        pass
    return "<bark-server>"


def encrypt_bark_payload(
    payload: dict[str, Any],
    key_bytes: bytes,
    *,
    iv: str = "",
    openssl_bin: str = "openssl",
) -> tuple[str, str]:
    """Encrypt a Bark push JSON payload with AES-CBC + PKCS7 via system `openssl`.

    Returns ``(base64_ciphertext, iv_16_ascii)`` matching the official Bark encrypted-push spec.
    """
    cipher = _AES_CIPHERS_BY_KEY_LEN.get(len(key_bytes))
    if not cipher:
        raise ValueError(f"Unsupported AES key length: {len(key_bytes)} bytes")
    iv_str = iv or secrets.token_hex(8)  # 16 ASCII chars == 16 bytes
    iv_bytes = iv_str.encode("utf-8")
    if len(iv_bytes) != 16:
        raise ValueError(f"Bark AES-CBC IV must be exactly 16 bytes (got {len(iv_bytes)})")
    if not shutil.which(openssl_bin):
        raise RuntimeError(f"'{openssl_bin}' binary not found on PATH for Bark AES encryption")

    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    proc = subprocess.run(
        [
            openssl_bin,
            "enc",
            cipher,
            "-K",
            key_bytes.hex(),
            "-iv",
            iv_bytes.hex(),
            "-base64",
            "-A",
        ],
        input=plaintext,
        capture_output=True,
        check=False,
        timeout=5,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"openssl AES-CBC encryption failed: {err or proc.returncode}")
    ciphertext = proc.stdout.decode("ascii", errors="strict").strip()
    if not ciphertext:
        raise RuntimeError("openssl produced empty Bark ciphertext")
    return ciphertext, iv_str


def _truncate_body(text: str, max_chars: int = 3000) -> str:
    clean = (text or "").strip()
    limit = max(120, int(max_chars))
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


class BarkNotifier(Notifier):
    """Pushes structured alerts to a local or remote Bark server with optional AES encryption."""

    def __init__(
        self,
        cfg: BarkNotificationConfig,
        device_key: str,
        *,
        encryption_key: bytes | None = None,
        progress_interval_sec: int = 45,
        timeout_sec: int = 10,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.cfg = cfg
        self.device_key = device_key.strip()
        self.encryption_key = encryption_key
        self.progress_interval_sec = progress_interval_sec
        self.timeout_sec = timeout_sec
        self._urlopen = urlopen
        self._lock = threading.Lock()
        self._last_progress_ts: dict[str, float] = {}

    @property
    def push_url(self) -> str:
        return f"{self.cfg.server_url.rstrip('/')}/push"

    def _build_request_body(
        self,
        title: str,
        body: str,
        *,
        url: str = "",
        group: str = "",
        level: str = "",
    ) -> dict[str, Any]:
        eff_group = (group or self.cfg.group or "coding-bot").strip()
        eff_level = (level or self.cfg.level or "active").strip()
        inner: dict[str, Any] = {
            "title": (title or "coding-bot").strip()[:160],
            "body": _truncate_body(body, max_chars=self.cfg.max_chars),
        }
        if eff_group:
            inner["group"] = eff_group
        if eff_level:
            inner["level"] = eff_level
        if self.cfg.sound:
            inner["sound"] = self.cfg.sound
        if self.cfg.icon:
            inner["icon"] = self.cfg.icon
        if url.strip():
            inner["url"] = url.strip()

        if self.encryption_key is not None:
            ciphertext, iv = encrypt_bark_payload(inner, self.encryption_key)
            outer: dict[str, Any] = {
                "device_key": self.device_key,
                "ciphertext": ciphertext,
                "iv": iv,
            }
            if eff_group:
                outer["group"] = eff_group
            return outer

        return {"device_key": self.device_key, **inner}

    def _send_push(
        self,
        title: str,
        body: str,
        *,
        url: str = "",
        group: str = "",
        level: str = "",
    ) -> bool:
        if not body.strip():
            return False
        safe_server = redact_bark_server_url(self.cfg.server_url)
        try:
            payload = self._build_request_body(title, body, url=url, group=group, level=level)
        except Exception as exc:
            logger.warning("Bark payload preparation failed (%s): %s", safe_server, exc)
            return False

        req = urllib.request.Request(
            self.push_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "User-Agent": "coding-bot/0.2",
            },
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            logger.warning("Bark push to %s failed: %s", safe_server, exc)
            return False

        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                code = parsed.get("code")
                if code is not None and int(code) != 200:
                    msg = parsed.get("message") or ""
                    logger.warning("Bark server (%s) returned code=%s msg=%s", safe_server, code, msg)
                    return False
        return True

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        if "started" not in self.cfg.events:
            return
        title = f"🚀 {snap.bot_name} · 开始处理"
        body = f"{snap.repo_slug} #{snap.issue_number}\n任务：{snap.job_id} | 模式：{snap.mode}"
        self._send_push(title, body, url=snap.html_url)

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        if "progress" not in self.cfg.events:
            return
        now = time.monotonic()
        with self._lock:
            last = self._last_progress_ts.get(snap.job_id, 0.0)
            if (now - last) < self.progress_interval_sec:
                return
            self._last_progress_ts[snap.job_id] = now
        title = f"⏳ {snap.bot_name} · 执行中"
        body = f"{snap.repo_slug} #{snap.issue_number} · 步骤 {snap.step_count}"
        if snap.last_event:
            body += f"\n{snap.last_event[:160]}"
        self._send_push(title, body, url=snap.html_url, level="passive")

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
        event_name = "finished" if status == "succeeded" else "failed"
        if event_name not in self.cfg.events:
            return
        icon = "✅" if status == "succeeded" else ("🛑" if status == "cancelled" else "❌")
        title = f"{icon} {snap.bot_name} · {status}"
        lines = [f"{snap.repo_slug} #{snap.issue_number} ({snap.mode})"]
        if summary:
            lines.append(summary[:300])
        if error:
            lines.append(f"错误：{error[:300]}")
        if patch_path:
            lines.append(f"补丁：{patch_path}")
        lvl = "timeSensitive" if status == "failed" else self.cfg.level
        self._send_push(title, "\n".join(lines), url=pr_url or snap.html_url, level=lvl)

    def on_quota_warning(self, message: str) -> None:
        if "quota_warning" not in self.cfg.events:
            return
        self._send_push("⚠️ coding-bot 配额预警", message, level="timeSensitive")

    def on_forge_event(self, event: ForgeEvent) -> None:
        if "forge_event" not in self.cfg.events:
            return
        label = FORGE_EVENT_LABELS.get(event.event_type, f"🔔 [{event.event_type}]")
        repo_short = event.repo_slug.rsplit("/", 1)[-1] if event.repo_slug else ""
        if event.event_type == "daily_digest":
            title = "📊 每日 PR 汇总"
            body = event.summary or format_forge_event_text(event)
        elif repo_short and event.issue_number > 0:
            title = f"{label} {repo_short} #{event.issue_number}"
            body = format_forge_event_text(event)
        else:
            title = label
            body = format_forge_event_text(event)
        lvl = (
            "timeSensitive"
            if event.event_type in _TIME_SENSITIVE_FORGE_EVENTS
            else self.cfg.level
        )
        self._send_push(title, body, url=event.html_url, level=lvl)


class BarkChannel(MessageChannel):
    """Outbound-only MessageChannel wrapper for Bark push notifications."""

    name = "bark"
    supports_inbound = False

    def __init__(self, notifier: BarkNotifier) -> None:
        self._notifier = notifier

    def as_notifier(self) -> Notifier:
        return self._notifier


def build_bark_channel(config: AppConfig) -> BarkChannel | None:
    """Channel factory registered under ``bark``."""
    bark_cfg = config.notifications.bark
    if bark_cfg is None:
        return None
    try:
        device_key = resolve_bark_device_key(bark_cfg)
        enc_key = resolve_bark_encryption_key(bark_cfg)
    except ConfigError as exc:
        logger.warning("Bark notifications disabled: %s", exc)
        return None
    notifier = BarkNotifier(
        bark_cfg,
        device_key,
        encryption_key=enc_key,
        progress_interval_sec=config.notifications.progress_interval_sec,
    )
    return BarkChannel(notifier)
