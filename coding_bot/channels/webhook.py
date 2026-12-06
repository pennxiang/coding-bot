"""Generic HTTP Webhook outbound notification channel plugin."""

from __future__ import annotations

from coding_bot.channels.base import MessageChannel
from coding_bot.config import AppConfig
from coding_bot.notifier import Notifier, WebhookNotifier


class WebhookChannel(MessageChannel):
    """Wraps WebhookNotifier as a pluggable MessageChannel."""

    name = "webhook"

    def __init__(self, notifier: WebhookNotifier) -> None:
        self._notifier = notifier

    def as_notifier(self) -> Notifier | None:
        return self._notifier


def build_webhook_channel(config: AppConfig) -> MessageChannel | None:
    """Create a WebhookChannel if `[notifications.webhook]` is configured."""
    wh_cfg = config.notifications.webhook
    if wh_cfg is None:
        return None
    return WebhookChannel(
        WebhookNotifier(
            wh_cfg,
            progress_interval_sec=config.notifications.progress_interval_sec,
        )
    )
