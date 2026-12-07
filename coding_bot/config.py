"""Configuration loading and fail-fast validation."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VALID_PROVIDER_TYPES = ("gitea", "github")
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_SESSION_CLEANUP = ("delete", "compact", "keep")
BUILTIN_CLI_AGENT_TYPES = ("agy", "claude", "codex")
BUILTIN_API_AGENT_TYPES = ("openai_api", "anthropic_api")
REGISTERED_CLI_AGENT_TYPES: set[str] = set(BUILTIN_CLI_AGENT_TYPES)
REGISTERED_API_AGENT_TYPES: set[str] = set(BUILTIN_API_AGENT_TYPES)
DEFAULT_API_BASE_URLS: dict[str, str] = {
    "openai_api": "https://api.openai.com/v1",
    "anthropic_api": "https://api.anthropic.com",
}


def register_agent_type(agent_type: str, *, is_api: bool = False) -> None:
    """Register an additional agent runner type (e.g., for downstream/enterprise harnesses)."""
    key = agent_type.strip().lower()
    if not key:
        raise ValueError("agent_type must be non-empty")
    if is_api:
        REGISTERED_API_AGENT_TYPES.add(key)
    else:
        REGISTERED_CLI_AGENT_TYPES.add(key)


def valid_agent_types() -> tuple[str, ...]:
    """Return sorted tuple of all currently registered CLI and API agent types."""
    return tuple(sorted(REGISTERED_CLI_AGENT_TYPES | REGISTERED_API_AGENT_TYPES))


def _is_loopback_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return (
        low.startswith("http://127.0.0.1")
        or low.startswith("http://localhost")
        or low.startswith("http://[::1]")
    )
_BRANCH_PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
DEFAULT_MODE_DEFAULTS: dict[str, tuple[str, int]] = {
    "ask": ("medium", 600),
    "review": ("high", 900),
    "plan": ("high", 900),
    "debug": ("high", 900),
    "fix": ("high", 3600),
    "dev": ("high", 7200),
}


class ConfigError(ValueError):
    """Raised when configuration or secret resolution is invalid."""


@dataclass(frozen=True)
class ModeDefaultsConfig:
    """Per-mode default effort and timeout."""

    effort: str
    timeout_sec: int


@dataclass(frozen=True)
class TelegramNotificationConfig:
    """Telegram Bot API settings for out-of-band live status cards and alerts."""

    chat_id: str
    bot_token_env: str = ""
    bot_token_keychain: str = ""
    api_base_url: str = "https://api.telegram.org"
    silent_progress: bool = True


@dataclass(frozen=True)
class WebhookNotificationConfig:
    """Generic HTTP webhook notification settings (Bark / Feishu / WeCom / Slack)."""

    url: str
    events: tuple[str, ...] = ("started", "finished", "failed", "quota_warning", "forge_event")


DEFAULT_WELINK_EVENTS: tuple[str, ...] = (
    "finished",
    "failed",
    "quota_warning",
    "forge_event",
)

DEFAULT_BARK_EVENTS: tuple[str, ...] = (
    "finished",
    "failed",
    "quota_warning",
    "forge_event",
)

VALID_BARK_LEVELS: tuple[str, ...] = ("active", "timeSensitive", "passive", "critical")


@dataclass(frozen=True)
class WeLinkNotificationConfig:
    """Huawei WeLink Group Robot webhook notification settings."""

    webhook_url: str = ""
    webhook_url_env: str = ""
    webhook_url_keychain: str = ""
    events: tuple[str, ...] = DEFAULT_WELINK_EVENTS
    max_chars: int = 2000


@dataclass(frozen=True)
class BarkNotificationConfig:
    """Self-hosted or standard Bark iOS/macOS push notification config."""

    server_url: str = "http://127.0.0.1:8080"
    device_key: str = ""
    device_key_env: str = ""
    device_key_keychain: str = ""
    encryption_key_env: str = ""
    encryption_key_keychain: str = ""
    group: str = "coding-bot"
    sound: str = ""
    level: str = "active"
    icon: str = ""
    events: tuple[str, ...] = DEFAULT_BARK_EVENTS
    max_chars: int = 3000


@dataclass(frozen=True)
class NotificationsConfig:
    """Out-of-band progress and alerting configuration."""

    progress_interval_sec: int = 45
    telegram: TelegramNotificationConfig | None = None
    webhook: WebhookNotificationConfig | None = None
    welink: WeLinkNotificationConfig | None = None
    bark: BarkNotificationConfig | None = None


@dataclass(frozen=True)
class WeixinConfig:
    """Personal WeChat ClawBot (Tencent iLink Bot HTTP protocol) channel & notifier."""

    enabled: bool = False
    api_base_url: str = "https://ilinkai.weixin.qq.com"
    credentials_path: Path = Path("~/.coding-bot/weixin-auth.json")
    bot_token_env: str = ""
    bot_token_keychain: str = ""
    allowed_user_ids: tuple[str, ...] = ()
    notify_on_finish: bool = True
    channel_version: str = "1.0.2"
    poll_timeout_sec: int = 40
    chat_enabled: bool = True
    chat_backend: str = "agy"
    chat_model: str = ""
    chat_effort: str = "medium"
    chat_timeout_sec: int = 300
    chat_session_ttl_hours: int = 24


@dataclass(frozen=True)
class GeneralConfig:
    """Top-level general daemon settings."""

    triggers: tuple[str, ...]
    reply_marker: str
    poll_interval_sec: int
    default_backend: str
    default_effort: str
    default_timeout_sec: int
    work_root: Path
    bot_name: str = "Coding Bot"
    branch_prefix: str = "coding-bot"
    prompts_dir: Path | None = None
    workspace_roots: tuple[Path, ...] = ()
    skip_permissions_on_write: bool = True
    max_concurrent_jobs: int = 4
    max_concurrent_write_jobs: int = 2
    idle_timeout_sec: int = 1200
    max_daily_jobs: int = 0
    max_daily_tokens: int = 0
    quota_warn_threshold_pct: int = 15
    quota_check_interval_sec: int = 900
    gc_interval_sec: int = 600
    log_retention_days: int = 14
    session_cleanup: str = "delete"
    confidence_threshold: int = 80
    git_clone_timeout_sec: int = 1200
    mode_defaults: dict[str, ModeDefaultsConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderConfig:
    """Configuration for a Git forge instance (Gitea or GitHub)."""

    name: str
    type: str
    base_url: str
    allowed_users: tuple[str, ...]
    token_env: str = ""
    token_keychain: str = ""
    tea_login: str = ""
    tea_bin: str = "tea"
    gh_auth: bool = False
    gh_host: str = ""
    gh_bin: str = "gh"
    draft_title_prefix: str = "WIP: "


@dataclass(frozen=True)
class RepoConfig:
    """Watched repository configuration."""

    provider: str
    slug: str
    poll_interval_sec: int | None = None
    default_backend: str | None = None
    protected_branches: tuple[str, ...] = ("main", "master", "release/*")
    allow_push_others_pr: bool = False
    pr_templates: tuple[str, ...] = ()
    comment_formatter_cmd: str = ""
    local_path: Path | None = None
    post_push_cmd: str = ""
    post_push_timeout_sec: int = 600
    post_push_comment: str = ""

    @property
    def repo_key(self) -> str:
        return f"{self.provider}:{self.slug}"


@dataclass(frozen=True)
class AgentConfig:
    """Configuration for one agent backend (headless CLI or direct HTTP API)."""

    name: str
    bin: str = ""
    default_model: str = ""
    model_aliases: dict[str, str] = field(default_factory=dict)
    max_budget_usd: float | None = None
    extra_args: tuple[str, ...] = ()
    type: str = ""
    base_url: str = ""
    api_key_env: str = ""
    api_key_keychain: str = ""
    max_tokens: int = 8192
    max_turns: int = 30
    command_timeout_sec: int = 120
    extra_headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)

    @property
    def effective_type(self) -> str:
        return (self.type or self.name).strip().lower()

    @property
    def is_api_backend(self) -> bool:
        return self.effective_type in REGISTERED_API_AGENT_TYPES


DEFAULT_CI_AUTHORS: tuple[str, ...] = (
    "jenkins",
    "ci",
    "ci-bot",
    "bot-ci",
    "gitea-actions",
    "github-actions[bot]",
    "github-actions",
    "drone",
)
DEFAULT_IGNORE_BODY_PATTERNS: tuple[str, ...] = (
    r"^/ci\b",
    r"^/retest\b",
    r"^/lgtm\b",
)
DEFAULT_GITHUB_NOTIFICATION_REASONS: tuple[str, ...] = (
    "mention",
    "review_requested",
    "assign",
    "author",
    "comment",
)
_DAILY_DIGEST_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class InboxConfig:
    """High-signal forge inbox watcher settings (comments, PR reviews, CI results)."""

    enabled: bool = False
    poll_interval_sec: int = 45
    watch_users: tuple[str, ...] = ()
    include_bot_touched: bool = True
    notify_comments: bool = True
    notify_mentions: bool = True
    notify_reviews: bool = True
    notify_review_requested: bool = True
    notify_ci_failure: bool = True
    notify_ci_success: bool = True
    notify_pr_merged: bool = True
    daily_digest_time: str = ""
    daily_digest_timezone: str = ""
    ci_pass_settle_sec: int = 30
    max_inline_comments: int = 5
    ci_authors: tuple[str, ...] = DEFAULT_CI_AUTHORS
    ignore_authors: tuple[str, ...] = ()
    ignore_body_patterns: tuple[str, ...] = DEFAULT_IGNORE_BODY_PATTERNS
    github_global_notifications: bool = False
    github_participating_only: bool = True
    github_notification_reasons: tuple[str, ...] = DEFAULT_GITHUB_NOTIFICATION_REASONS


@dataclass(frozen=True)
class AppConfig:
    """Root validated application configuration."""

    general: GeneralConfig
    providers: dict[str, ProviderConfig]
    repos: tuple[RepoConfig, ...]
    agents: dict[str, AgentConfig]
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    weixin: WeixinConfig | None = None
    inbox: InboxConfig | None = None

    def get_mode_defaults(self, mode: str) -> ModeDefaultsConfig:
        if mode in self.general.mode_defaults:
            return self.general.mode_defaults[mode]
        effort, timeout = DEFAULT_MODE_DEFAULTS.get(
            mode, (self.general.default_effort, self.general.default_timeout_sec)
        )
        return ModeDefaultsConfig(effort=effort, timeout_sec=timeout)


def _require_non_empty_str(mapping: dict[str, Any], key: str, ctx: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{ctx}: '{key}' must be a non-empty string")
    return val.strip()


def _parse_mode_defaults(raw_modes: Any) -> dict[str, ModeDefaultsConfig]:
    result: dict[str, ModeDefaultsConfig] = {
        mode: ModeDefaultsConfig(effort=effort, timeout_sec=timeout)
        for mode, (effort, timeout) in DEFAULT_MODE_DEFAULTS.items()
    }
    if raw_modes is None:
        return result
    if not isinstance(raw_modes, dict):
        raise ConfigError("[general.mode_defaults] must be a table")
    for mode, cfg in raw_modes.items():
        if not isinstance(cfg, dict):
            raise ConfigError(f"[general.mode_defaults.{mode}] must be a table")
        base_effort, base_timeout = DEFAULT_MODE_DEFAULTS.get(mode, ("high", 900))
        effort = cfg.get("effort", base_effort)
        timeout = cfg.get("timeout_sec", base_timeout)
        if effort not in VALID_EFFORTS:
            raise ConfigError(
                f"[general.mode_defaults.{mode}].effort must be one of {VALID_EFFORTS}"
            )
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 0:
            raise ConfigError(
                f"[general.mode_defaults.{mode}].timeout_sec must be a non-negative integer (0 = unlimited)"
            )
        result[mode] = ModeDefaultsConfig(effort=effort, timeout_sec=timeout)
    return result


def _parse_notifications(raw_notif: Any) -> NotificationsConfig:
    if raw_notif is None:
        return NotificationsConfig()
    if not isinstance(raw_notif, dict):
        raise ConfigError("[notifications] must be a table")

    progress_interval = raw_notif.get("progress_interval_sec", 45)
    if not isinstance(progress_interval, int) or progress_interval <= 0:
        raise ConfigError("[notifications].progress_interval_sec must be a positive integer")

    tg_cfg: TelegramNotificationConfig | None = None
    raw_tg = raw_notif.get("telegram")
    if raw_tg is not None:
        if not isinstance(raw_tg, dict):
            raise ConfigError("[notifications.telegram] must be a table")
        chat_id = str(raw_tg.get("chat_id", "")).strip()
        if not chat_id:
            raise ConfigError("[notifications.telegram].chat_id must be non-empty")
        token_env = str(raw_tg.get("bot_token_env", "")).strip()
        token_keychain = str(raw_tg.get("bot_token_keychain", "")).strip()
        if not token_env and not token_keychain:
            raise ConfigError(
                "[notifications.telegram] must specify bot_token_env or bot_token_keychain"
            )
        api_base = str(raw_tg.get("api_base_url", "https://api.telegram.org")).strip().rstrip("/")
        silent_progress = raw_tg.get("silent_progress", True)
        if not isinstance(silent_progress, bool):
            raise ConfigError("[notifications.telegram].silent_progress must be a boolean")
        tg_cfg = TelegramNotificationConfig(
            chat_id=chat_id,
            bot_token_env=token_env,
            bot_token_keychain=token_keychain,
            api_base_url=api_base or "https://api.telegram.org",
            silent_progress=silent_progress,
        )

    wh_cfg: WebhookNotificationConfig | None = None
    raw_wh = raw_notif.get("webhook")
    if raw_wh is not None:
        if not isinstance(raw_wh, dict):
            raise ConfigError("[notifications.webhook] must be a table")
        url = _require_non_empty_str(raw_wh, "url", "[notifications.webhook]")
        events_raw = raw_wh.get(
            "events", ["started", "finished", "failed", "quota_warning", "forge_event"]
        )
        if not isinstance(events_raw, list) or not all(
            isinstance(e, str) and e.strip() for e in events_raw
        ):
            raise ConfigError("[notifications.webhook].events must be a list of strings")
        wh_cfg = WebhookNotificationConfig(
            url=url,
            events=tuple(e.strip().lower() for e in events_raw),
        )

    welink_cfg: WeLinkNotificationConfig | None = None
    raw_wl = raw_notif.get("welink")
    if raw_wl is not None:
        if not isinstance(raw_wl, dict):
            raise ConfigError("[notifications.welink] must be a table")
        wl_url = str(raw_wl.get("webhook_url", "")).strip()
        wl_env = str(raw_wl.get("webhook_url_env", "")).strip()
        wl_kc = str(raw_wl.get("webhook_url_keychain", "")).strip()
        if not wl_url and not wl_env and not wl_kc:
            raise ConfigError(
                "[notifications.welink] must specify webhook_url, webhook_url_env, or webhook_url_keychain"
            )
        wl_events_raw = raw_wl.get("events", list(DEFAULT_WELINK_EVENTS))
        if not isinstance(wl_events_raw, list) or not all(
            isinstance(e, str) and e.strip() for e in wl_events_raw
        ):
            raise ConfigError("[notifications.welink].events must be a list of strings")
        wl_max_chars = raw_wl.get("max_chars", 2000)
        if not isinstance(wl_max_chars, int) or wl_max_chars <= 0:
            raise ConfigError("[notifications.welink].max_chars must be a positive integer")
        welink_cfg = WeLinkNotificationConfig(
            webhook_url=wl_url,
            webhook_url_env=wl_env,
            webhook_url_keychain=wl_kc,
            events=tuple(e.strip().lower() for e in wl_events_raw),
            max_chars=wl_max_chars,
        )

    bark_cfg: BarkNotificationConfig | None = None
    raw_bark = raw_notif.get("bark")
    if raw_bark is not None:
        if not isinstance(raw_bark, dict):
            raise ConfigError("[notifications.bark] must be a table")
        b_server = str(raw_bark.get("server_url", "http://127.0.0.1:8080")).strip().rstrip("/")
        if not b_server.startswith(("http://", "https://")):
            raise ConfigError("[notifications.bark].server_url must start with http:// or https://")
        b_key = str(raw_bark.get("device_key", "")).strip()
        b_key_env = str(raw_bark.get("device_key_env", "")).strip()
        b_key_kc = str(raw_bark.get("device_key_keychain", "")).strip()
        if not b_key and not b_key_env and not b_key_kc:
            raise ConfigError(
                "[notifications.bark] must specify device_key, device_key_env, or device_key_keychain"
            )
        b_enc_env = str(raw_bark.get("encryption_key_env", "")).strip()
        b_enc_kc = str(raw_bark.get("encryption_key_keychain", "")).strip()
        b_group = str(raw_bark.get("group", "coding-bot")).strip() or "coding-bot"
        b_sound = str(raw_bark.get("sound", "")).strip()
        b_level = str(raw_bark.get("level", "active")).strip() or "active"
        if b_level not in VALID_BARK_LEVELS:
            raise ConfigError(
                f"[notifications.bark].level must be one of {VALID_BARK_LEVELS} (got '{b_level}')"
            )
        b_icon = str(raw_bark.get("icon", "")).strip()
        b_events_raw = raw_bark.get("events", list(DEFAULT_BARK_EVENTS))
        if not isinstance(b_events_raw, list) or not all(
            isinstance(e, str) and e.strip() for e in b_events_raw
        ):
            raise ConfigError("[notifications.bark].events must be a list of strings")
        b_max_chars = raw_bark.get("max_chars", 3000)
        if not isinstance(b_max_chars, int) or isinstance(b_max_chars, bool) or b_max_chars <= 0:
            raise ConfigError("[notifications.bark].max_chars must be a positive integer")
        bark_cfg = BarkNotificationConfig(
            server_url=b_server,
            device_key=b_key,
            device_key_env=b_key_env,
            device_key_keychain=b_key_kc,
            encryption_key_env=b_enc_env,
            encryption_key_keychain=b_enc_kc,
            group=b_group,
            sound=b_sound,
            level=b_level,
            icon=b_icon,
            events=tuple(e.strip().lower() for e in b_events_raw),
            max_chars=b_max_chars,
        )

    return NotificationsConfig(
        progress_interval_sec=progress_interval,
        telegram=tg_cfg,
        webhook=wh_cfg,
        welink=welink_cfg,
        bark=bark_cfg,
    )


def _parse_weixin(raw_wx: Any, work_root: Path) -> WeixinConfig | None:
    if raw_wx is None:
        return None
    if not isinstance(raw_wx, dict):
        raise ConfigError("[weixin] must be a table")
    enabled = raw_wx.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("[weixin].enabled must be a boolean")
    api_base = str(raw_wx.get("api_base_url", "https://ilinkai.weixin.qq.com")).strip().rstrip("/")
    creds_raw = str(raw_wx.get("credentials_path", str(work_root / "weixin-auth.json"))).strip()
    token_env = str(raw_wx.get("bot_token_env", "")).strip()
    token_keychain = str(raw_wx.get("bot_token_keychain", "")).strip()
    allowed_raw = raw_wx.get("allowed_user_ids", [])
    if not isinstance(allowed_raw, list) or not all(
        isinstance(u, str) and u.strip() for u in allowed_raw
    ):
        raise ConfigError("[weixin].allowed_user_ids must be a list of strings")
    notify_on_finish = raw_wx.get("notify_on_finish", True)
    if not isinstance(notify_on_finish, bool):
        raise ConfigError("[weixin].notify_on_finish must be a boolean")
    channel_version = str(raw_wx.get("channel_version", "1.0.2")).strip() or "1.0.2"
    poll_timeout = raw_wx.get("poll_timeout_sec", 40)
    if not isinstance(poll_timeout, int) or poll_timeout <= 0:
        raise ConfigError("[weixin].poll_timeout_sec must be a positive integer")
    chat_enabled = raw_wx.get("chat_enabled", True)
    if not isinstance(chat_enabled, bool):
        raise ConfigError("[weixin].chat_enabled must be a boolean")
    chat_backend = str(raw_wx.get("chat_backend", "agy")).strip().lower() or "agy"
    chat_model = str(raw_wx.get("chat_model", "")).strip()
    chat_effort = str(raw_wx.get("chat_effort", "medium")).strip().lower() or "medium"
    if chat_effort not in VALID_EFFORTS:
        raise ConfigError(f"[weixin].chat_effort must be one of {VALID_EFFORTS}")
    chat_timeout_sec = raw_wx.get("chat_timeout_sec", 300)
    if not isinstance(chat_timeout_sec, int) or chat_timeout_sec <= 0:
        raise ConfigError("[weixin].chat_timeout_sec must be a positive integer")
    chat_session_ttl_hours = raw_wx.get("chat_session_ttl_hours", 24)
    if not isinstance(chat_session_ttl_hours, int) or chat_session_ttl_hours < 0:
        raise ConfigError("[weixin].chat_session_ttl_hours must be a non-negative integer")

    return WeixinConfig(
        enabled=enabled,
        api_base_url=api_base or "https://ilinkai.weixin.qq.com",
        credentials_path=Path(creds_raw).expanduser(),
        bot_token_env=token_env,
        bot_token_keychain=token_keychain,
        allowed_user_ids=tuple(u.strip() for u in allowed_raw),
        notify_on_finish=notify_on_finish,
        channel_version=channel_version,
        poll_timeout_sec=poll_timeout,
        chat_enabled=chat_enabled,
        chat_backend=chat_backend,
        chat_model=chat_model,
        chat_effort=chat_effort,
        chat_timeout_sec=chat_timeout_sec,
        chat_session_ttl_hours=chat_session_ttl_hours,
    )


def _parse_str_list(raw_inbox: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    val = raw_inbox.get(key)
    if val is None:
        return default
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ConfigError(f"[inbox].{key} must be a list of non-empty strings")
    return tuple(x.strip() for x in val)


def _parse_bool_opt(raw_inbox: dict[str, Any], key: str, default: bool) -> bool:
    val = raw_inbox.get(key, default)
    if not isinstance(val, bool):
        raise ConfigError(f"[inbox].{key} must be a boolean")
    return val


def _parse_inbox(raw_inbox: Any) -> InboxConfig | None:
    if raw_inbox is None:
        return None
    if not isinstance(raw_inbox, dict):
        raise ConfigError("[inbox] must be a table")

    enabled = _parse_bool_opt(raw_inbox, "enabled", True)
    poll_interval_sec = raw_inbox.get("poll_interval_sec", 45)
    if (
        not isinstance(poll_interval_sec, int)
        or isinstance(poll_interval_sec, bool)
        or poll_interval_sec <= 0
    ):
        raise ConfigError("[inbox].poll_interval_sec must be a positive integer")

    ci_pass_settle_sec = raw_inbox.get("ci_pass_settle_sec", 30)
    if (
        not isinstance(ci_pass_settle_sec, int)
        or isinstance(ci_pass_settle_sec, bool)
        or ci_pass_settle_sec < 0
    ):
        raise ConfigError("[inbox].ci_pass_settle_sec must be a non-negative integer")

    max_inline_comments = raw_inbox.get("max_inline_comments", 5)
    if (
        not isinstance(max_inline_comments, int)
        or isinstance(max_inline_comments, bool)
        or max_inline_comments <= 0
    ):
        raise ConfigError("[inbox].max_inline_comments must be a positive integer")

    watch_users = _parse_str_list(raw_inbox, "watch_users", ())
    ci_authors = _parse_str_list(raw_inbox, "ci_authors", DEFAULT_CI_AUTHORS)
    ignore_authors = _parse_str_list(raw_inbox, "ignore_authors", ())
    ignore_body_patterns = _parse_str_list(
        raw_inbox, "ignore_body_patterns", DEFAULT_IGNORE_BODY_PATTERNS
    )
    for pat in ignore_body_patterns:
        try:
            re.compile(pat, re.IGNORECASE | re.MULTILINE)
        except re.error as exc:
            raise ConfigError(f"[inbox].ignore_body_patterns invalid regex '{pat}': {exc}") from exc

    github_notification_reasons = tuple(
        r.lower()
        for r in _parse_str_list(
            raw_inbox, "github_notification_reasons", DEFAULT_GITHUB_NOTIFICATION_REASONS
        )
    )

    daily_digest_time = str(raw_inbox.get("daily_digest_time", "") or "").strip()
    if daily_digest_time and not _DAILY_DIGEST_TIME_RE.match(daily_digest_time):
        raise ConfigError(
            f"[inbox].daily_digest_time must be in 24-hour 'HH:MM' format (got '{daily_digest_time}')"
        )

    daily_digest_timezone = str(raw_inbox.get("daily_digest_timezone", "") or "").strip()
    if daily_digest_timezone:
        try:
            ZoneInfo(daily_digest_timezone)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
            raise ConfigError(
                f"[inbox].daily_digest_timezone is not a valid IANA timezone "
                f"'{daily_digest_timezone}': {exc}"
            ) from exc

    return InboxConfig(
        enabled=enabled,
        poll_interval_sec=poll_interval_sec,
        watch_users=watch_users,
        include_bot_touched=_parse_bool_opt(raw_inbox, "include_bot_touched", True),
        notify_comments=_parse_bool_opt(raw_inbox, "notify_comments", True),
        notify_mentions=_parse_bool_opt(raw_inbox, "notify_mentions", True),
        notify_reviews=_parse_bool_opt(raw_inbox, "notify_reviews", True),
        notify_review_requested=_parse_bool_opt(raw_inbox, "notify_review_requested", True),
        notify_ci_failure=_parse_bool_opt(raw_inbox, "notify_ci_failure", True),
        notify_ci_success=_parse_bool_opt(raw_inbox, "notify_ci_success", True),
        notify_pr_merged=_parse_bool_opt(raw_inbox, "notify_pr_merged", True),
        daily_digest_time=daily_digest_time,
        daily_digest_timezone=daily_digest_timezone,
        ci_pass_settle_sec=ci_pass_settle_sec,
        max_inline_comments=max_inline_comments,
        ci_authors=ci_authors,
        ignore_authors=ignore_authors,
        ignore_body_patterns=ignore_body_patterns,
        github_global_notifications=_parse_bool_opt(
            raw_inbox, "github_global_notifications", False
        ),
        github_participating_only=_parse_bool_opt(
            raw_inbox, "github_participating_only", True
        ),
        github_notification_reasons=github_notification_reasons,
    )


def load_config(path: str | Path) -> AppConfig:
    """Load and strictly validate config.toml."""
    cfg_path = Path(path).expanduser()
    if not cfg_path.is_file():
        raise ConfigError(f"Config file not found: {cfg_path}")
    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {cfg_path}: {exc}") from exc

    general_raw = raw.get("general")
    if not isinstance(general_raw, dict):
        raise ConfigError("Missing [general] section")

    triggers_raw = general_raw.get("triggers")
    if (
        not isinstance(triggers_raw, list)
        or not triggers_raw
        or not all(isinstance(t, str) and t.strip() for t in triggers_raw)
    ):
        raise ConfigError("[general].triggers must be a non-empty list of strings")

    reply_marker = _require_non_empty_str(general_raw, "reply_marker", "[general]")
    poll_interval_sec = general_raw.get("poll_interval_sec", 15)
    if not isinstance(poll_interval_sec, int) or poll_interval_sec <= 0:
        raise ConfigError("[general].poll_interval_sec must be a positive integer")

    default_backend = _require_non_empty_str(general_raw, "default_backend", "[general]")
    default_effort = _require_non_empty_str(general_raw, "default_effort", "[general]")
    if default_effort not in VALID_EFFORTS:
        raise ConfigError(f"[general].default_effort must be one of {VALID_EFFORTS}")

    default_timeout_sec = general_raw.get("default_timeout_sec", 900)
    if (
        not isinstance(default_timeout_sec, int)
        or isinstance(default_timeout_sec, bool)
        or default_timeout_sec < 0
    ):
        raise ConfigError(
            "[general].default_timeout_sec must be a non-negative integer (0 = unlimited)"
        )

    work_root_str = _require_non_empty_str(general_raw, "work_root", "[general]")

    bot_name_raw = general_raw.get("bot_name", "Coding Bot")
    if not isinstance(bot_name_raw, str) or not bot_name_raw.strip():
        raise ConfigError("[general].bot_name must be a non-empty string")
    bot_name = bot_name_raw.strip()

    branch_prefix_raw = general_raw.get("branch_prefix", "coding-bot")
    if not isinstance(branch_prefix_raw, str) or not branch_prefix_raw.strip():
        raise ConfigError("[general].branch_prefix must be a non-empty string")
    branch_prefix = branch_prefix_raw.strip().strip("/")
    if not branch_prefix or not _BRANCH_PREFIX_RE.match(branch_prefix) or ".." in branch_prefix:
        raise ConfigError(
            f"[general].branch_prefix '{branch_prefix_raw}' contains invalid git ref characters"
        )

    prompts_dir_raw = general_raw.get("prompts_dir")
    prompts_dir: Path | None = None
    if prompts_dir_raw is not None:
        if not isinstance(prompts_dir_raw, str):
            raise ConfigError("[general].prompts_dir must be a string path")
        if prompts_dir_raw.strip():
            prompts_dir = Path(prompts_dir_raw.strip()).expanduser()

    workspace_roots_raw = general_raw.get("workspace_roots", [])
    if not isinstance(workspace_roots_raw, list) or not all(
        isinstance(p, str) and p.strip() for p in workspace_roots_raw
    ):
        raise ConfigError("[general].workspace_roots must be a list of non-empty path strings")
    workspace_roots = tuple(Path(p.strip()).expanduser() for p in workspace_roots_raw)

    skip_permissions_on_write = general_raw.get("skip_permissions_on_write", True)
    if not isinstance(skip_permissions_on_write, bool):
        raise ConfigError("[general].skip_permissions_on_write must be a boolean")

    max_concurrent_jobs = general_raw.get("max_concurrent_jobs", 4)
    if not isinstance(max_concurrent_jobs, int) or max_concurrent_jobs <= 0:
        raise ConfigError("[general].max_concurrent_jobs must be a positive integer")

    max_concurrent_write_jobs = general_raw.get("max_concurrent_write_jobs", 2)
    if not isinstance(max_concurrent_write_jobs, int) or max_concurrent_write_jobs <= 0:
        raise ConfigError("[general].max_concurrent_write_jobs must be a positive integer")

    idle_timeout_sec = general_raw.get("idle_timeout_sec", 1200)
    if not isinstance(idle_timeout_sec, int) or idle_timeout_sec < 0:
        raise ConfigError("[general].idle_timeout_sec must be a non-negative integer")

    max_daily_jobs = general_raw.get("max_daily_jobs", 0)
    if not isinstance(max_daily_jobs, int) or max_daily_jobs < 0:
        raise ConfigError("[general].max_daily_jobs must be a non-negative integer")

    max_daily_tokens = general_raw.get("max_daily_tokens", 0)
    if not isinstance(max_daily_tokens, int) or max_daily_tokens < 0:
        raise ConfigError("[general].max_daily_tokens must be a non-negative integer")

    quota_warn_threshold_pct = general_raw.get("quota_warn_threshold_pct", 15)
    if (
        not isinstance(quota_warn_threshold_pct, int)
        or quota_warn_threshold_pct < 0
        or quota_warn_threshold_pct > 100
    ):
        raise ConfigError("[general].quota_warn_threshold_pct must be an integer 0..100")

    quota_check_interval_sec = general_raw.get("quota_check_interval_sec", 900)
    if not isinstance(quota_check_interval_sec, int) or quota_check_interval_sec <= 0:
        raise ConfigError("[general].quota_check_interval_sec must be a positive integer")

    gc_interval_sec = general_raw.get("gc_interval_sec", 600)
    if not isinstance(gc_interval_sec, int) or gc_interval_sec <= 0:
        raise ConfigError("[general].gc_interval_sec must be a positive integer")

    log_retention_days = general_raw.get("log_retention_days", 14)
    if not isinstance(log_retention_days, int) or log_retention_days <= 0:
        raise ConfigError("[general].log_retention_days must be a positive integer")

    session_cleanup_raw = general_raw.get("session_cleanup", "delete")
    if (
        not isinstance(session_cleanup_raw, str)
        or session_cleanup_raw.strip().lower() not in VALID_SESSION_CLEANUP
    ):
        raise ConfigError(f"[general].session_cleanup must be one of {VALID_SESSION_CLEANUP}")
    session_cleanup = session_cleanup_raw.strip().lower()

    confidence_threshold = general_raw.get("confidence_threshold", 80)
    if (
        not isinstance(confidence_threshold, int)
        or confidence_threshold < 0
        or confidence_threshold > 100
    ):
        raise ConfigError("[general].confidence_threshold must be an integer 0..100")

    git_clone_timeout_sec = general_raw.get("git_clone_timeout_sec", 1200)
    if not isinstance(git_clone_timeout_sec, int) or git_clone_timeout_sec <= 0:
        raise ConfigError("[general].git_clone_timeout_sec must be a positive integer")

    mode_defaults = _parse_mode_defaults(general_raw.get("mode_defaults"))

    general = GeneralConfig(
        triggers=tuple(t.strip() for t in triggers_raw),
        reply_marker=reply_marker,
        poll_interval_sec=poll_interval_sec,
        default_backend=default_backend,
        default_effort=default_effort,
        default_timeout_sec=default_timeout_sec,
        work_root=Path(work_root_str).expanduser(),
        bot_name=bot_name,
        branch_prefix=branch_prefix,
        prompts_dir=prompts_dir,
        workspace_roots=workspace_roots,
        skip_permissions_on_write=skip_permissions_on_write,
        max_concurrent_jobs=max_concurrent_jobs,
        max_concurrent_write_jobs=max_concurrent_write_jobs,
        idle_timeout_sec=idle_timeout_sec,
        max_daily_jobs=max_daily_jobs,
        max_daily_tokens=max_daily_tokens,
        quota_warn_threshold_pct=quota_warn_threshold_pct,
        quota_check_interval_sec=quota_check_interval_sec,
        gc_interval_sec=gc_interval_sec,
        log_retention_days=log_retention_days,
        session_cleanup=session_cleanup,
        confidence_threshold=confidence_threshold,
        git_clone_timeout_sec=git_clone_timeout_sec,
        mode_defaults=mode_defaults,
    )

    providers_raw = raw.get("providers")
    if not isinstance(providers_raw, dict) or not providers_raw:
        raise ConfigError("Missing or empty [providers] section")

    providers: dict[str, ProviderConfig] = {}
    for pname, pcfg in providers_raw.items():
        if not isinstance(pcfg, dict):
            raise ConfigError(f"[providers.{pname}] must be a table")
        ptype = _require_non_empty_str(pcfg, "type", f"[providers.{pname}]").lower()
        if ptype not in VALID_PROVIDER_TYPES:
            raise ConfigError(
                f"[providers.{pname}].type must be one of {VALID_PROVIDER_TYPES}"
            )
        base_url = _require_non_empty_str(pcfg, "base_url", f"[providers.{pname}]")
        allowed_raw = pcfg.get("allowed_users")
        if (
            not isinstance(allowed_raw, list)
            or not allowed_raw
            or not all(isinstance(u, str) and u.strip() for u in allowed_raw)
        ):
            raise ConfigError(
                f"[providers.{pname}].allowed_users must be a non-empty list of usernames"
            )
        token_env = str(pcfg.get("token_env", "")).strip()
        token_keychain = str(pcfg.get("token_keychain", "")).strip()
        tea_login = str(pcfg.get("tea_login", "")).strip()
        tea_bin = str(pcfg.get("tea_bin", "tea")).strip() or "tea"
        gh_auth = pcfg.get("gh_auth", False)
        if not isinstance(gh_auth, bool):
            raise ConfigError(f"[providers.{pname}].gh_auth must be a boolean")
        gh_host = str(pcfg.get("gh_host", "")).strip()
        gh_bin = str(pcfg.get("gh_bin", "gh")).strip() or "gh"
        if tea_login and ptype != "gitea":
            raise ConfigError(
                f"[providers.{pname}].tea_login is only supported for type = 'gitea'"
            )
        if (gh_auth or gh_host) and ptype != "github":
            raise ConfigError(
                f"[providers.{pname}].gh_auth is only supported for type = 'github'"
            )
        if not token_env and not token_keychain and not tea_login and not gh_auth:
            raise ConfigError(
                f"[providers.{pname}] must specify at least one of token_env, token_keychain, tea_login, or gh_auth"
            )
        draft_title_prefix = str(pcfg.get("draft_title_prefix", "WIP: "))
        providers[pname] = ProviderConfig(
            name=pname,
            type=ptype,
            base_url=base_url.rstrip("/"),
            allowed_users=tuple(u.strip() for u in allowed_raw),
            token_env=token_env,
            token_keychain=token_keychain,
            tea_login=tea_login,
            tea_bin=tea_bin,
            gh_auth=gh_auth,
            gh_host=gh_host,
            gh_bin=gh_bin,
            draft_title_prefix=draft_title_prefix,
        )

    agents_raw = raw.get("agents")
    if not isinstance(agents_raw, dict) or not agents_raw:
        raise ConfigError("Missing or empty [agents] section")

    agents: dict[str, AgentConfig] = {}
    for aname, acfg in agents_raw.items():
        if not isinstance(acfg, dict):
            raise ConfigError(f"[agents.{aname}] must be a table")
        agent_type = str(acfg.get("type", "")).strip().lower()
        effective_type = agent_type or aname.lower()
        if effective_type not in (REGISTERED_CLI_AGENT_TYPES | REGISTERED_API_AGENT_TYPES):
            raise ConfigError(
                f"[agents.{aname}].type '{effective_type}' must be one of {valid_agent_types()}"
            )
        is_api = effective_type in REGISTERED_API_AGENT_TYPES
        if is_api:
            bin_name = str(acfg.get("bin", "")).strip()
        else:
            bin_name = _require_non_empty_str(acfg, "bin", f"[agents.{aname}]")
        default_model = _require_non_empty_str(acfg, "default_model", f"[agents.{aname}]")
        aliases_raw = acfg.get("model_aliases", {})
        if not isinstance(aliases_raw, dict):
            raise ConfigError(f"[agents.{aname}.model_aliases] must be a table")
        aliases: dict[str, str] = {}
        for k, v in aliases_raw.items():
            if not isinstance(k, str) or not isinstance(v, str) or not v.strip():
                raise ConfigError(
                    f"[agents.{aname}.model_aliases.{k}] must map to a non-empty string"
                )
            aliases[k.lower()] = v.strip()
        max_budget = acfg.get("max_budget_usd")
        if max_budget is not None and (
            not isinstance(max_budget, (int, float)) or max_budget <= 0
        ):
            raise ConfigError(f"[agents.{aname}].max_budget_usd must be > 0")
        extra_args_raw = acfg.get("extra_args", [])
        if not isinstance(extra_args_raw, list) or not all(
            isinstance(x, str) for x in extra_args_raw
        ):
            raise ConfigError(f"[agents.{aname}].extra_args must be a list of strings")

        base_url = str(acfg.get("base_url", "")).strip().rstrip("/")
        if is_api and not base_url:
            base_url = DEFAULT_API_BASE_URLS.get(effective_type, "")
        api_key_env = str(acfg.get("api_key_env", "")).strip()
        api_key_keychain = str(acfg.get("api_key_keychain", "")).strip()
        if is_api and not api_key_env and not api_key_keychain and not _is_loopback_url(base_url):
            raise ConfigError(
                f"[agents.{aname}] (type='{effective_type}') must specify api_key_env or api_key_keychain"
            )

        max_tokens = acfg.get("max_tokens", 8192)
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
            raise ConfigError(f"[agents.{aname}].max_tokens must be a positive integer")

        max_turns = acfg.get("max_turns", 30)
        if not isinstance(max_turns, int) or isinstance(max_turns, bool) or max_turns <= 0:
            raise ConfigError(f"[agents.{aname}].max_turns must be a positive integer")

        command_timeout_sec = acfg.get("command_timeout_sec", 120)
        if (
            not isinstance(command_timeout_sec, int)
            or isinstance(command_timeout_sec, bool)
            or command_timeout_sec <= 0
        ):
            raise ConfigError(f"[agents.{aname}].command_timeout_sec must be a positive integer")

        extra_headers_raw = acfg.get("extra_headers", {})
        if not isinstance(extra_headers_raw, dict):
            raise ConfigError(f"[agents.{aname}.extra_headers] must be a table")
        extra_headers: dict[str, str] = {}
        for k, v in extra_headers_raw.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str):
                raise ConfigError(f"[agents.{aname}.extra_headers.{k}] must map to a string")
            extra_headers[k.strip()] = v

        env_raw = acfg.get("env", {})
        if not isinstance(env_raw, dict):
            raise ConfigError(f"[agents.{aname}.env] must be a table")
        env_map: dict[str, str] = {}
        for k, v in env_raw.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str):
                raise ConfigError(f"[agents.{aname}.env.{k}] must map to a string")
            env_map[k.strip()] = v

        agents[aname.lower()] = AgentConfig(
            name=aname.lower(),
            bin=bin_name,
            default_model=default_model,
            model_aliases=aliases,
            max_budget_usd=float(max_budget) if max_budget is not None else None,
            extra_args=tuple(extra_args_raw),
            type=agent_type,
            base_url=base_url,
            api_key_env=api_key_env,
            api_key_keychain=api_key_keychain,
            max_tokens=max_tokens,
            max_turns=max_turns,
            command_timeout_sec=command_timeout_sec,
            extra_headers=extra_headers,
            env=env_map,
        )

    if default_backend.lower() not in agents:
        raise ConfigError(
            f"[general].default_backend '{default_backend}' is not defined under [agents]"
        )

    repos_raw = raw.get("repos")
    if not isinstance(repos_raw, list) or not repos_raw:
        raise ConfigError("At least one [[repos]] entry is required")

    repos: list[RepoConfig] = []
    seen_repo_keys: set[str] = set()
    for idx, rcfg in enumerate(repos_raw):
        ctx = f"[[repos]]#{idx}"
        if not isinstance(rcfg, dict):
            raise ConfigError(f"{ctx} must be a table")
        provider_name = _require_non_empty_str(rcfg, "provider", ctx)
        if provider_name not in providers:
            raise ConfigError(f"{ctx}.provider '{provider_name}' is not defined in [providers]")
        slug = _require_non_empty_str(rcfg, "slug", ctx)
        if "/" not in slug:
            raise ConfigError(f"{ctx}.slug '{slug}' must be in 'owner/repo' format")
        r_poll = rcfg.get("poll_interval_sec")
        if r_poll is not None and (not isinstance(r_poll, int) or r_poll <= 0):
            raise ConfigError(f"{ctx}.poll_interval_sec must be a positive integer")
        r_backend = rcfg.get("default_backend")
        if r_backend is not None:
            if not isinstance(r_backend, str) or r_backend.lower() not in agents:
                raise ConfigError(f"{ctx}.default_backend '{r_backend}' is not in [agents]")
            r_backend = r_backend.lower()
        protected_raw = rcfg.get("protected_branches", ["main", "master", "release/*"])
        if not isinstance(protected_raw, list) or not all(
            isinstance(b, str) and b.strip() for b in protected_raw
        ):
            raise ConfigError(f"{ctx}.protected_branches must be a list of strings")
        allow_push_others = rcfg.get("allow_push_others_pr", False)
        if not isinstance(allow_push_others, bool):
            raise ConfigError(f"{ctx}.allow_push_others_pr must be a boolean")
        pr_templates_raw = rcfg.get("pr_templates", [])
        if not isinstance(pr_templates_raw, list) or not all(
            isinstance(t, str) and t.strip() for t in pr_templates_raw
        ):
            raise ConfigError(f"{ctx}.pr_templates must be a list of strings")
        formatter_cmd = str(rcfg.get("comment_formatter_cmd", "")).strip()
        post_push_cmd = str(rcfg.get("post_push_cmd", "")).strip()
        post_push_timeout_sec = rcfg.get("post_push_timeout_sec", 600)
        if not isinstance(post_push_timeout_sec, int) or post_push_timeout_sec <= 0:
            raise ConfigError(f"{ctx}.post_push_timeout_sec must be a positive integer")
        post_push_comment = str(rcfg.get("post_push_comment", "")).strip()
        local_path_raw = rcfg.get("local_path")
        local_path: Path | None = None
        if local_path_raw is not None:
            if not isinstance(local_path_raw, str):
                raise ConfigError(f"{ctx}.local_path must be a string path")
            if local_path_raw.strip():
                local_path = Path(local_path_raw.strip()).expanduser()

        repo_obj = RepoConfig(
            provider=provider_name,
            slug=slug,
            poll_interval_sec=r_poll,
            default_backend=r_backend,
            protected_branches=tuple(b.strip() for b in protected_raw),
            allow_push_others_pr=allow_push_others,
            pr_templates=tuple(t.strip() for t in pr_templates_raw),
            comment_formatter_cmd=formatter_cmd,
            local_path=local_path,
            post_push_cmd=post_push_cmd,
            post_push_timeout_sec=post_push_timeout_sec,
            post_push_comment=post_push_comment,
        )
        if repo_obj.repo_key in seen_repo_keys:
            raise ConfigError(f"Duplicate repository entry: {repo_obj.repo_key}")
        seen_repo_keys.add(repo_obj.repo_key)
        repos.append(repo_obj)

    notifications = _parse_notifications(raw.get("notifications"))
    weixin = _parse_weixin(raw.get("weixin"), general.work_root)
    inbox = _parse_inbox(raw.get("inbox"))

    return AppConfig(
        general=general,
        providers=providers,
        repos=tuple(repos),
        agents=agents,
        notifications=notifications,
        weixin=weixin,
        inbox=inbox,
    )


def resolve_secret(*, env_var: str = "", keychain_service: str = "", label: str = "secret") -> str:
    """Resolve a secret from environment variable or macOS Keychain."""
    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            return env_val

    if keychain_service:
        try:
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", keychain_service, "-w"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except FileNotFoundError:
            pass
        except subprocess.SubprocessError as exc:
            raise ConfigError(f"Failed to read keychain item '{keychain_service}': {exc}") from exc

    sources = []
    if env_var:
        sources.append(f"env:${env_var}")
    if keychain_service:
        sources.append(f"keychain:{keychain_service}")
    raise ConfigError(f"No secret found for {label} (checked {', '.join(sources)})")


def resolve_token(provider_cfg: ProviderConfig) -> str:
    """Resolve provider access token from env, macOS Keychain, tea login, or gh CLI, failing fast."""
    if provider_cfg.token_env or provider_cfg.token_keychain:
        try:
            return resolve_secret(
                env_var=provider_cfg.token_env,
                keychain_service=provider_cfg.token_keychain,
                label=f"provider '{provider_cfg.name}'",
            )
        except ConfigError:
            if not provider_cfg.tea_login and not provider_cfg.gh_auth:
                raise

    if provider_cfg.tea_login:
        try:
            proc = subprocess.run(
                [provider_cfg.tea_bin, "logins", "helper", "get"],
                input=f"url={provider_cfg.base_url}\n\n",
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if line.startswith("password="):
                        val = line.split("=", 1)[1].strip()
                        if val:
                            return val
        except FileNotFoundError:
            pass
        except subprocess.SubprocessError as exc:
            raise ConfigError(
                f"Failed to read credentials from tea login '{provider_cfg.tea_login}': {exc}"
            ) from exc

    if provider_cfg.gh_auth:
        cmd = [provider_cfg.gh_bin, "auth", "token"]
        if provider_cfg.gh_host:
            cmd.extend(["--hostname", provider_cfg.gh_host])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except FileNotFoundError:
            pass
        except subprocess.SubprocessError as exc:
            raise ConfigError(
                f"Failed to read credentials from gh CLI '{provider_cfg.gh_bin}': {exc}"
            ) from exc

    sources = []
    if provider_cfg.token_env:
        sources.append(f"env:${provider_cfg.token_env}")
    if provider_cfg.token_keychain:
        sources.append(f"keychain:{provider_cfg.token_keychain}")
    if provider_cfg.tea_login:
        sources.append(f"tea:{provider_cfg.tea_login}")
    if provider_cfg.gh_auth:
        host_s = f"@{provider_cfg.gh_host}" if provider_cfg.gh_host else ""
        sources.append(f"gh:{provider_cfg.gh_bin}{host_s}")
    raise ConfigError(
        f"No access token found for provider '{provider_cfg.name}' (checked {', '.join(sources)})"
    )
