"""Personal WeChat ClawBot bidirectional channel plugin (Tencent iLink API)."""

from __future__ import annotations

import logging

from coding_bot.channels.base import InboundHandler, InboundMessage, MessageChannel
from coding_bot.config import AppConfig
from coding_bot.notifier import Notifier
from coding_bot.weixin import (
    WeixinBridge,
    WeixinILinkClient,
    WeixinMessage,
    WeixinNotifier,
    WeixinStateCache,
    load_weixin_credentials,
)

logger = logging.getLogger("coding_bot.channels.weixin")


class WeixinChannel(MessageChannel):
    """Bidirectional WeChat ClawBot channel combining WeixinBridge (inbound) and WeixinNotifier (outbound)."""

    name = "weixin"

    def __init__(
        self,
        *,
        client: WeixinILinkClient,
        state_cache: WeixinStateCache,
        allowed_user_ids: tuple[str, ...],
        notifier: WeixinNotifier,
        poll_timeout_sec: int = 40,
    ) -> None:
        self.client = client
        self.state_cache = state_cache
        self.allowed_user_ids = allowed_user_ids
        self.poll_timeout_sec = poll_timeout_sec
        self._notifier = notifier
        self.bridge: WeixinBridge | None = None

    def as_notifier(self) -> Notifier | None:
        return self._notifier

    def start(self, on_message: InboundHandler) -> None:
        def _adapt(wx_msg: WeixinMessage) -> str | None:
            return on_message(
                InboundMessage(
                    channel=self.name,
                    msg_id=wx_msg.msg_id,
                    user_id=wx_msg.from_user_id,
                    text=wx_msg.text,
                    reply_context=wx_msg.context_token,
                    raw=wx_msg.raw,
                )
            )

        self.bridge = WeixinBridge(
            client=self.client,
            state_cache=self.state_cache,
            allowed_user_ids=self.allowed_user_ids,
            on_message=_adapt,
            poll_timeout_sec=self.poll_timeout_sec,
        )
        self.bridge.start()

    def stop(self) -> None:
        if self.bridge is not None:
            self.bridge.stop()

    def send_reply(self, user_id: str, text: str, reply_context: str = "") -> bool:
        if self.bridge is not None:
            return self.bridge.send_reply(user_id, text, reply_context)
        tok = reply_context
        if not tok:
            latest = self.state_cache.get_latest_context(user_id)
            if latest is not None and (not user_id or latest[0] == user_id):
                tok = latest[1]
        if not user_id or not tok or not text.strip():
            return False
        return self.client.send_text(user_id, text, tok)


def build_weixin_channel(config: AppConfig) -> MessageChannel | None:
    """Create a WeixinChannel if `[weixin]` is enabled and credentials exist."""
    wx_cfg = config.weixin
    if wx_cfg is None or not wx_cfg.enabled:
        return None
    creds = load_weixin_credentials(wx_cfg)
    if creds is None:
        logger.warning(
            "WeChat ClawBot is enabled in config but no credentials found; "
            "run `coding-bot weixin-login --config config.toml` first."
        )
        return None
    wx_cache = WeixinStateCache(config.general.work_root / "weixin-state.json")
    wx_client = WeixinILinkClient(
        base_url=creds.base_url,
        bot_token=creds.bot_token,
        channel_version=wx_cfg.channel_version,
    )
    allowed_wx = wx_cfg.allowed_user_ids or ((creds.user_id,) if creds.user_id else ())
    wx_notifier = WeixinNotifier(
        wx_client,
        wx_cache,
        preferred_user_id=creds.user_id or (allowed_wx[0] if allowed_wx else ""),
        notify_on_finish=wx_cfg.notify_on_finish,
    )
    return WeixinChannel(
        client=wx_client,
        state_cache=wx_cache,
        allowed_user_ids=allowed_wx,
        notifier=wx_notifier,
        poll_timeout_sec=wx_cfg.poll_timeout_sec,
    )
