"""Zero-dependency personal WeChat ClawBot client, notifier, and command bridge (Tencent iLink API)."""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from coding_bot.config import ConfigError, WeixinConfig, resolve_secret
from coding_bot.models import ForgeEvent
from coding_bot.notifier import Notifier, ProgressSnapshot, format_forge_event_text

logger = logging.getLogger("coding_bot.weixin")

MAX_WEIXIN_TEXT_CHARS = 3500


@dataclass(frozen=True)
class WeixinCredentials:
    """Persisted iLink Bot credentials obtained via QR code scan."""

    bot_token: str
    base_url: str = "https://ilinkai.weixin.qq.com"
    bot_id: str = ""
    user_id: str = ""


@dataclass(frozen=True)
class WeixinMessage:
    """Normalized inbound text message from `/ilink/bot/getupdates`."""

    msg_id: str
    from_user_id: str
    text: str
    context_token: str
    raw: dict[str, Any]


def _random_wechat_uin() -> str:
    val = random.randint(1, 0xFFFFFFFF)
    return base64.b64encode(str(val).encode("ascii")).decode("ascii")


def _extract_text_from_msg(raw_msg: dict[str, Any]) -> str:
    """Extract plain text from iLink `item_list` (type=1 text_item) or fallback fields."""
    items = raw_msg.get("item_list")
    if isinstance(items, list):
        parts: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            text_item = item.get("text_item")
            if isinstance(text_item, dict) and text_item.get("text"):
                parts.append(str(text_item["text"]))
        if parts:
            return "\n".join(parts).strip()

    content = raw_msg.get("content")
    if isinstance(content, dict) and content.get("text"):
        return str(content["text"]).strip()
    if isinstance(raw_msg.get("text"), str):
        return raw_msg["text"].strip()
    return ""


def _split_chunks(text: str, max_chars: int = MAX_WEIXIN_TEXT_CHARS) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while len(remaining) > max_chars:
        cut = remaining.rfind("\n", 0, max_chars)
        if cut < max_chars // 2:
            cut = max_chars
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def load_weixin_credentials(cfg: WeixinConfig) -> WeixinCredentials | None:
    """Resolve WeChat iLink credentials from credentials_path, env var, or macOS Keychain."""
    base_url = cfg.api_base_url
    bot_id = ""
    user_id = ""
    file_token = ""

    cred_path = Path(cfg.credentials_path).expanduser()
    if cred_path.is_file():
        try:
            data = json.loads(cred_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                file_token = str(data.get("bot_token") or "").strip()
                if data.get("base_url"):
                    base_url = str(data["base_url"]).strip().rstrip("/")
                bot_id = str(data.get("bot_id") or "").strip()
                user_id = str(data.get("user_id") or "").strip()
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read WeChat credentials file %s: %s", cred_path, exc)

    if cfg.bot_token_env or cfg.bot_token_keychain:
        try:
            tok = resolve_secret(
                env_var=cfg.bot_token_env,
                keychain_service=cfg.bot_token_keychain,
                label="weixin ilink bot",
            )
            return WeixinCredentials(
                bot_token=tok,
                base_url=base_url,
                bot_id=bot_id,
                user_id=user_id,
            )
        except ConfigError:
            pass

    if file_token:
        return WeixinCredentials(
            bot_token=file_token,
            base_url=base_url,
            bot_id=bot_id,
            user_id=user_id,
        )
    return None


def save_weixin_credentials(
    creds: WeixinCredentials,
    credentials_path: Path,
    *,
    keychain_service: str = "",
) -> None:
    """Persist iLink credentials with 0600 permissions (and optionally to macOS Keychain)."""
    target = Path(credentials_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bot_token": creds.bot_token,
        "base_url": creds.base_url,
        "bot_id": creds.bot_id,
        "user_id": creds.user_id,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)

    if keychain_service and shutil.which("security"):
        user = os.environ.get("USER", "default")
        subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-a",
                user,
                "-s",
                keychain_service,
                "-w",
                creds.bot_token,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )


class WeixinStateCache:
    """Thread-safe persistent cache for iLink cursor, `context_token`, and offline pending pushes."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = Path(state_path).expanduser()
        self._lock = threading.Lock()
        self._cursor = ""
        self._contexts: dict[str, dict[str, Any]] = {}
        self._pending_pushes: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._cursor = str(data.get("cursor") or "")
                ctxs = data.get("contexts")
                if isinstance(ctxs, dict):
                    self._contexts = ctxs
                pending = data.get("pending_pushes")
                if isinstance(pending, list):
                    self._pending_pushes = [
                        item for item in pending if isinstance(item, dict) and item.get("text")
                    ]
        except (OSError, json.JSONDecodeError):
            pass

    def _save_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "cursor": self._cursor,
            "contexts": self._contexts,
            "pending_pushes": self._pending_pushes,
        }
        self.state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def get_cursor(self) -> str:
        with self._lock:
            return self._cursor

    def set_cursor(self, cursor: str) -> None:
        with self._lock:
            if cursor != self._cursor:
                self._cursor = cursor
                self._save_locked()

    def update_context(self, user_id: str, context_token: str) -> None:
        if not user_id or not context_token:
            return
        with self._lock:
            self._contexts[user_id] = {
                "context_token": context_token,
                "updated_at": time.time(),
            }
            self._save_locked()

    def get_latest_context(self, preferred_user_id: str = "") -> tuple[str, str] | None:
        """Return (user_id, context_token) for the preferred or most recently active user."""
        with self._lock:
            if preferred_user_id and preferred_user_id in self._contexts:
                tok = str(self._contexts[preferred_user_id].get("context_token") or "")
                if tok:
                    return preferred_user_id, tok
            best_uid = ""
            best_tok = ""
            best_ts = -1.0
            for uid, entry in self._contexts.items():
                tok = str(entry.get("context_token") or "")
                ts = float(entry.get("updated_at") or 0.0)
                if tok and ts >= best_ts:
                    best_uid, best_tok, best_ts = uid, tok, ts
            if best_uid and best_tok:
                return best_uid, best_tok
            return None

    def enqueue_pending_push(
        self,
        text: str,
        *,
        dedupe_key: str = "",
        max_items: int = 20,
    ) -> int:
        """Persist an undelivered outbound push so it auto-flushes on next inbound DM."""
        clean = text.strip()
        if not clean:
            return 0
        limit = max(1, max_items)
        with self._lock:
            self._pending_pushes = [
                item
                for item in self._pending_pushes
                if not (
                    (dedupe_key and item.get("key") == dedupe_key)
                    or item.get("text") == clean
                )
            ]
            self._pending_pushes.append(
                {"text": clean, "ts": time.time(), "key": dedupe_key}
            )
            if len(self._pending_pushes) > limit:
                self._pending_pushes = self._pending_pushes[-limit:]
            self._save_locked()
            return len(self._pending_pushes)

    def drain_pending_pushes(self, *, max_age_sec: float = 86400.0) -> list[dict[str, Any]]:
        """Atomically pop all non-expired pending pushes in chronological order."""
        now = time.time()
        with self._lock:
            if not self._pending_pushes:
                return []
            valid = [
                dict(item)
                for item in self._pending_pushes
                if (now - float(item.get("ts") or 0.0)) <= max_age_sec
            ]
            self._pending_pushes = []
            self._save_locked()
            return valid

    def requeue_pending_pushes(
        self, items: list[dict[str, Any]], *, max_items: int = 20
    ) -> None:
        """Re-prepend pending items if auto-flush delivery failed."""
        if not items:
            return
        limit = max(1, max_items)
        with self._lock:
            merged = list(items) + list(self._pending_pushes)
            if len(merged) > limit:
                merged = merged[-limit:]
            self._pending_pushes = merged
            self._save_locked()

    def pending_push_count(self, *, max_age_sec: float = 86400.0) -> int:
        now = time.time()
        with self._lock:
            return sum(
                1
                for item in self._pending_pushes
                if (now - float(item.get("ts") or 0.0)) <= max_age_sec
            )


class WeixinILinkClient:
    """Pure-stdlib HTTP client for Tencent WeChat iLink Bot API (`ilinkai.weixin.qq.com`)."""

    def __init__(
        self,
        *,
        base_url: str = "https://ilinkai.weixin.qq.com",
        bot_token: str = "",
        channel_version: str = "1.0.2",
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bot_token = bot_token
        self.channel_version = channel_version
        self._urlopen = urlopen

    def _headers(self, *, authenticated: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "X-WECHAT-UIN": _random_wechat_uin(),
            "User-Agent": "coding-bot/0.2",
        }
        if authenticated and self.bot_token:
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["Authorization"] = f"Bearer {self.bot_token}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout_sec: int = 15,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(authenticated=authenticated),
            method=method,
        )
        with self._urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}

    def fetch_qrcode(self, bot_type: int = 3) -> tuple[str, str]:
        """Request a login QR code; returns (qrcode_token, qrcode_img_content_url)."""
        res = self._request_json(
            "GET",
            "/ilink/bot/get_bot_qrcode",
            query={"bot_type": bot_type},
            timeout_sec=15,
            authenticated=False,
        )
        inner = res.get("data") if isinstance(res.get("data"), dict) else res
        qrcode_tok = str(inner.get("qrcode") or "").strip()
        img_content = str(inner.get("qrcode_img_content") or "").strip()
        if not qrcode_tok or not img_content:
            raise RuntimeError(f"Unexpected get_bot_qrcode response: {res}")
        return qrcode_tok, img_content

    def poll_qrcode_status(self, qrcode_token: str) -> dict[str, Any]:
        """Check current scan/confirm status for a QR login session."""
        res = self._request_json(
            "GET",
            "/ilink/bot/get_qrcode_status",
            query={"qrcode": qrcode_token},
            timeout_sec=35,
            authenticated=False,
        )
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def get_updates(self, cursor: str = "", timeout_sec: int = 40) -> tuple[str, list[WeixinMessage]]:
        """Long-poll `/ilink/bot/getupdates` for inbound personal WeChat messages."""
        try:
            res = self._request_json(
                "POST",
                "/ilink/bot/getupdates",
                payload={
                    "get_updates_buf": cursor,
                    "base_info": {"channel_version": self.channel_version},
                },
                timeout_sec=timeout_sec,
                authenticated=True,
            )
        except (TimeoutError, socket.timeout):
            return cursor, []
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                return cursor, []
            raise

        ret_code = res.get("ret")
        if ret_code not in (None, 0):
            raise RuntimeError(f"iLink getupdates failed (ret={ret_code}): {res.get('errmsg', '')}")

        new_cursor = str(res.get("get_updates_buf") or cursor)
        raw_msgs = res.get("msgs") or []
        messages: list[WeixinMessage] = []
        for idx, item in enumerate(raw_msgs):
            if not isinstance(item, dict):
                continue
            # Ignore bot's own echo messages (message_type == 2 is outbound bot reply).
            if item.get("message_type") == 2:
                continue
            from_uid = str(item.get("from_user_id") or "").strip()
            ctx_tok = str(item.get("context_token") or "").strip()
            text = _extract_text_from_msg(item)
            msg_id = str(item.get("msg_id") or item.get("client_id") or f"wx-{int(time.time())}-{idx}")
            if from_uid and text:
                messages.append(
                    WeixinMessage(
                        msg_id=msg_id,
                        from_user_id=from_uid,
                        text=text,
                        context_token=ctx_tok,
                        raw=item,
                    )
                )
        return new_cursor, messages

    def send_text(
        self,
        to_user_id: str,
        text: str,
        context_token: str,
        *,
        timeout_sec: int = 15,
    ) -> bool:
        """Send text (auto-chunked <= 3500 chars) via `/ilink/bot/sendmessage`."""
        if not to_user_id or not context_token:
            return False
        chunks = _split_chunks(text)
        if not chunks:
            return False

        for chunk in chunks:
            payload = {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": to_user_id,
                    "client_id": f"cb-{uuid.uuid4().hex[:16]}",
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": context_token,
                    "item_list": [
                        {
                            "type": 1,
                            "text_item": {"text": chunk},
                        }
                    ],
                },
                "base_info": {"channel_version": self.channel_version},
            }
            try:
                res = self._request_json(
                    "POST",
                    "/ilink/bot/sendmessage",
                    payload=payload,
                    timeout_sec=timeout_sec,
                    authenticated=True,
                )
            except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, OSError) as exc:
                logger.warning("WeChat iLink sendmessage HTTP error: %s", exc)
                return False

            ret_code = res.get("ret")
            if ret_code not in (None, 0):
                logger.warning(
                    "WeChat iLink sendmessage rejected (ret=%s, errmsg=%s) — context_token may have expired.",
                    ret_code,
                    res.get("errmsg", ""),
                )
                return False
        return True


class WeixinNotifier(Notifier):
    """Best-effort WeChat notifier on job finish/failure/quota warning (no noisy progress spam)."""

    def __init__(
        self,
        client: WeixinILinkClient,
        state_cache: WeixinStateCache,
        *,
        preferred_user_id: str = "",
        notify_on_finish: bool = True,
    ) -> None:
        self.client = client
        self.state_cache = state_cache
        self.preferred_user_id = preferred_user_id
        self.notify_on_finish = notify_on_finish

    def _try_push(
        self,
        text: str,
        *,
        dedupe_key: str = "",
        queue_on_failure: bool = True,
    ) -> bool:
        ctx = self.state_cache.get_latest_context(self.preferred_user_id)
        if ctx is not None:
            uid, tok = ctx
            if self.client.send_text(uid, text, tok):
                return True
        if queue_on_failure:
            pending = self.state_cache.enqueue_pending_push(text, dedupe_key=dedupe_key)
            logger.info(
                "WeChat push queued for auto-flush on next DM (pending=%d)",
                pending,
            )
        return False

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        # WeChat does not support in-place message editing; never spam progress messages.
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
        if not self.notify_on_finish:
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
        self._try_push("\n".join(lines), dedupe_key=f"job:{snap.job_id}")

    def on_quota_warning(self, message: str) -> None:
        self._try_push(f"⚠️ 订阅配额预警\n{message}", dedupe_key=f"quota:{message[:80]}")

    def on_forge_event(self, event: ForgeEvent) -> None:
        text = format_forge_event_text(event)
        key = event.dedupe_key or f"{event.repo_key}:{event.issue_number}:{event.event_type}:{event.summary[:60]}"
        if not self._try_push(text, dedupe_key=f"forge:{key}"):
            logger.info(
                "WeChat inbox push queued for %s #%d (%s) — will auto-flush on next DM.",
                event.repo_slug,
                event.issue_number,
                event.event_type,
            )


class WeixinBridge:
    """Background long-polling thread routing personal WeChat ClawBot messages to CodingBotDaemon."""

    def __init__(
        self,
        *,
        client: WeixinILinkClient,
        state_cache: WeixinStateCache,
        allowed_user_ids: tuple[str, ...],
        on_message: Callable[[WeixinMessage], str | None],
        poll_timeout_sec: int = 40,
    ) -> None:
        self.client = client
        self.state_cache = state_cache
        self.allowed_user_ids = tuple(u for u in allowed_user_ids if u)
        self._on_message = on_message
        self.poll_timeout_sec = poll_timeout_sec
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def is_user_allowed(self, user_id: str) -> bool:
        if not self.allowed_user_ids:
            return True
        return user_id in self.allowed_user_ids

    def send_reply(self, user_id: str, text: str, context_token: str = "") -> bool:
        """Send an asynchronous reply back to a WeChat user using their context_token."""
        tok = context_token
        if not tok:
            latest = self.state_cache.get_latest_context(user_id)
            if latest is not None and (not user_id or latest[0] == user_id):
                tok = latest[1]
        if not user_id or not tok or not text.strip():
            return False
        return self.client.send_text(user_id, text, tok)

    def poll_once(self) -> int:
        """Execute one iLink `getupdates` round; return number of handled messages."""
        cursor = self.state_cache.get_cursor()
        new_cursor, messages = self.client.get_updates(cursor, timeout_sec=self.poll_timeout_sec)
        if new_cursor != cursor:
            self.state_cache.set_cursor(new_cursor)

        handled = 0
        for msg in messages:
            if not self.is_user_allowed(msg.from_user_id):
                logger.info("Ignored WeChat message from non-whitelisted user: %s", msg.from_user_id)
                continue
            self.state_cache.update_context(msg.from_user_id, msg.context_token)
            try:
                reply = self._on_message(msg)
            except Exception as exc:
                logger.exception("WeChat command handler failed: %s", exc)
                reply = f"❌ 处理指令出错：{exc}"
            if reply and msg.context_token:
                self.client.send_text(msg.from_user_id, reply, msg.context_token)
            if msg.context_token:
                self._flush_pending_pushes(msg.from_user_id, msg.context_token)
            handled += 1
        return handled

    def _flush_pending_pushes(self, user_id: str, context_token: str) -> int:
        """Deliver queued offline notifications once an inbound DM refreshes context_token."""
        items = self.state_cache.drain_pending_pushes()
        if not items:
            return 0
        if len(items) == 1:
            digest = f"📬 补发离线期间未送达的 1 条通知：\n\n{items[0]['text']}"
        else:
            parts = [f"📬 补发离线期间未送达的 {len(items)} 条通知："]
            for idx, item in enumerate(items, 1):
                parts.append(f"--- [{idx}/{len(items)}] ---\n{item['text']}")
            digest = "\n\n".join(parts)
        if not self.client.send_text(user_id, digest, context_token):
            self.state_cache.requeue_pending_pushes(items)
            return 0
        logger.info("Flushed %d pending WeChat notification(s) to %s", len(items), user_id)
        return len(items)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop, name="weixin-ilink-bridge", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        logger.info("WeChat ClawBot iLink bridge started")
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.warning("WeChat iLink poll error: %s", exc)
                self._stop_event.wait(5.0)


def render_qr_to_terminal(url: str) -> str:
    """Render a scannable terminal QR code via `qrencode` if installed, else return URL."""
    qrencode = shutil.which("qrencode")
    if qrencode:
        try:
            proc = subprocess.run(
                [qrencode, "-t", "ANSIUTF8", url],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout
        except (OSError, subprocess.SubprocessError):
            pass
    return f"QR URL: {url}"
