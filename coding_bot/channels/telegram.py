"""Telegram outbound notification channel plugin."""

from __future__ import annotations

import logging

from coding_bot.channels.base import MessageChannel
from coding_bot.config import AppConfig, ConfigError, resolve_secret
from coding_bot.notifier import Notifier, TelegramNotifier

logger = logging.getLogger("coding_bot.channels.telegram")


class TelegramChannel(MessageChannel):
    """Wraps TelegramNotifier as a pluggable MessageChannel."""

    name = "telegram"

    def __init__(self, notifier: TelegramNotifier) -> None:
        self._notifier = notifier

    def as_notifier(self) -> Notifier | None:
        return self._notifier


def build_telegram_channel(config: AppConfig) -> MessageChannel | None:
    """Create a TelegramChannel if `[notifications.telegram]` is configured."""
    tg_cfg = config.notifications.telegram
    if tg_cfg is None:
        return None
    try:
        token = resolve_secret(
            env_var=tg_cfg.bot_token_env,
            keychain_service=tg_cfg.bot_token_keychain,
            label="telegram bot",
        )
    except ConfigError as exc:
        logger.warning("Telegram channel disabled: %s", exc)
        return None
    return TelegramChannel(
        TelegramNotifier(
            tg_cfg,
            token,
            progress_interval_sec=config.notifications.progress_interval_sec,
        )
    )
