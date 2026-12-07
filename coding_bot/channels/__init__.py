"""Extensible messaging channel registry combining outbound notifiers and bidirectional IM bridges."""

from __future__ import annotations

import logging
from typing import Callable

from coding_bot.channels.bark import build_bark_channel
from coding_bot.channels.base import InboundHandler, InboundMessage, MessageChannel
from coding_bot.channels.telegram import build_telegram_channel
from coding_bot.channels.webhook import build_webhook_channel
from coding_bot.channels.weixin import build_weixin_channel
from coding_bot.channels.welink import build_welink_channel
from coding_bot.config import AppConfig
from coding_bot.notifier import CompositeNotifier, Notifier, NullNotifier

logger = logging.getLogger("coding_bot.channels")

ChannelFactory = Callable[[AppConfig], MessageChannel | None]

_CHANNEL_REGISTRY: dict[str, ChannelFactory] = {
    "telegram": build_telegram_channel,
    "webhook": build_webhook_channel,
    "welink": build_welink_channel,
    "bark": build_bark_channel,
    "weixin": build_weixin_channel,
}


def register_channel_type(name: str, factory: ChannelFactory) -> None:
    """Register or replace a messaging channel plugin factory (e.g. WeCom, Feishu, Slack)."""
    key = name.strip().lower()
    if not key:
        raise ValueError("channel name must be non-empty")
    _CHANNEL_REGISTRY[key] = factory


def unregister_channel_type(name: str) -> None:
    """Unregister a channel plugin factory by name (useful for downstream distributions)."""
    _CHANNEL_REGISTRY.pop(name.strip().lower(), None)


def registered_channel_types() -> tuple[str, ...]:
    """Return tuple of currently registered channel plugin names."""
    return tuple(_CHANNEL_REGISTRY.keys())


def create_channels(config: AppConfig) -> list[MessageChannel]:
    """Instantiate all active MessageChannel plugins for the given AppConfig."""
    active: list[MessageChannel] = []
    for name, factory in list(_CHANNEL_REGISTRY.items()):
        try:
            ch = factory(config)
        except Exception as exc:
            logger.warning("Channel plugin '%s' failed to initialize: %s", name, exc)
            continue
        if ch is not None:
            active.append(ch)
    return active


def compose_channel_notifier(
    channels: list[MessageChannel],
    *,
    extra_notifier: Notifier | None = None,
) -> Notifier:
    """Combine all channel notifiers (plus optional injected notifier) into one Notifier."""
    notifiers: list[Notifier] = []
    if extra_notifier is not None and not isinstance(extra_notifier, NullNotifier):
        notifiers.append(extra_notifier)
    for ch in channels:
        n = ch.as_notifier()
        if n is not None and not isinstance(n, NullNotifier):
            notifiers.append(n)
    if not notifiers:
        return NullNotifier()
    if len(notifiers) == 1:
        return notifiers[0]
    return CompositeNotifier(notifiers)


__all__ = [
    "ChannelFactory",
    "InboundHandler",
    "InboundMessage",
    "MessageChannel",
    "compose_channel_notifier",
    "create_channels",
    "register_channel_type",
    "registered_channel_types",
    "unregister_channel_type",
]
