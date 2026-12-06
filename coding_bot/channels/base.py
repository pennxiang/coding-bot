"""Unified bidirectional messaging channel abstraction and plugin registry."""

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass, field
from typing import Any, Callable

from coding_bot.notifier import Notifier


@dataclass(frozen=True)
class InboundMessage:
    """Channel-agnostic inbound message delivered to CodingBotDaemon."""

    channel: str
    msg_id: str
    user_id: str
    text: str
    reply_context: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


InboundHandler = Callable[[InboundMessage], str | None]


class MessageChannel(ABC):
    """Unified interface for messaging integrations (inbound commands + outbound notifications).

    A channel may be outbound-only (e.g. Webhook, Telegram push-only) or fully bidirectional
    (e.g. personal WeChat ClawBot, WeCom, Feishu, Slack).
    """

    name: str = ""

    def as_notifier(self) -> Notifier | None:
        """Return an outbound Notifier for job progress/finish/quota/inbox alerts, or None."""
        return None

    def start(self, on_message: InboundHandler) -> None:
        """Start receiving inbound messages (no-op for outbound-only channels)."""
        return None

    def stop(self) -> None:
        """Stop any background listeners gracefully (no-op for outbound-only channels)."""
        return None

    def send_reply(self, user_id: str, text: str, reply_context: str = "") -> bool:
        """Send an asynchronous reply back to a user on this channel."""
        return False
