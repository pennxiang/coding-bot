"""Command-line entrypoint for coding-bot."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import shutil
import signal
import sys
from pathlib import Path

from coding_bot.board import BoardService, format_board_text, snapshot_to_dict
from coding_bot.channels import compose_channel_notifier, create_channels
from coding_bot.config import AppConfig, ConfigError, load_config, resolve_secret, resolve_token
from coding_bot.daemon import CodingBotDaemon
from coding_bot.inbox import InboxWatcher, format_inbox_history_text
from coding_bot.models import Comment, ForgeEvent
from coding_bot.notifier import NullNotifier, ProgressSnapshot, create_notifier
from coding_bot.parser import CommandParseError, parse_comment
from coding_bot.providers import create_provider
from coding_bot.quota import fetch_agy_usage, format_quota_markdown
from coding_bot.sessions import (
    SessionLedger,
    configure_install_git_hook_parser,
    dispatch_session_command,
    load_hook_config,
    register_session_subcommands,
)
from coding_bot.store import StateStore, utc_now_iso
from coding_bot.weixin import (
    WeixinCredentials,
    WeixinILinkClient,
    load_weixin_credentials,
    render_qr_to_terminal,
    save_weixin_credentials,
)
from coding_bot.workspace import discover_workspace_repos


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _cmd_check_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    print(
        f"Config OK: {len(cfg.providers)} provider(s), "
        f"{len(cfg.repos)} repo(s), {len(cfg.agents)} agent(s)"
    )
    print(f"Bot name: {cfg.general.bot_name}")
    print(f"Triggers: {', '.join(cfg.general.triggers)}")
    print(
        f"Default backend: {cfg.general.default_backend}, "
        f"work_root: {cfg.general.work_root}, "
        f"concurrency: {cfg.general.max_concurrent_jobs} (write={cfg.general.max_concurrent_write_jobs}), "
        f"idle_timeout: {cfg.general.idle_timeout_sec}s, "
        f"skip_permissions_on_write: {cfg.general.skip_permissions_on_write}, "
        f"session_cleanup: {cfg.general.session_cleanup}"
    )
    if cfg.general.max_daily_jobs or cfg.general.max_daily_tokens:
        print(
            f"Daily budget: max_jobs={cfg.general.max_daily_jobs or 'unlimited'}, "
            f"max_tokens={cfg.general.max_daily_tokens or 'unlimited'}"
        )
    notif_channels = []
    if cfg.notifications.telegram is not None:
        notif_channels.append(f"telegram(chat_id={cfg.notifications.telegram.chat_id})")
    if cfg.notifications.webhook is not None:
        notif_channels.append("webhook")
    if cfg.notifications.welink is not None:
        notif_channels.append("welink")
    if cfg.notifications.bark is not None:
        enc_tag = (
            ", aes-encrypted"
            if (
                cfg.notifications.bark.encryption_key_env
                or cfg.notifications.bark.encryption_key_keychain
            )
            else ""
        )
        notif_channels.append(f"bark({cfg.notifications.bark.server_url}{enc_tag})")
    if notif_channels:
        print(
            f"Notifications: {', '.join(notif_channels)} "
            f"(progress_interval={cfg.notifications.progress_interval_sec}s)"
        )
    if cfg.weixin is not None:
        wx_state = "enabled" if cfg.weixin.enabled else "disabled"
        print(f"WeChat ClawBot: {wx_state} (credentials={cfg.weixin.credentials_path})")
    if cfg.inbox is not None:
        inbox_state = "enabled" if cfg.inbox.enabled else "disabled"
        digest_info = ""
        if cfg.inbox.daily_digest_time:
            tz_s = cfg.inbox.daily_digest_timezone or "local"
            digest_info = f", daily_digest={cfg.inbox.daily_digest_time} ({tz_s})"
        print(
            f"Inbox watcher: {inbox_state} "
            f"(poll_interval={cfg.inbox.poll_interval_sec}s, "
            f"reviews={cfg.inbox.notify_reviews}, "
            f"ci_fail={cfg.inbox.notify_ci_failure}, "
            f"ci_pass={cfg.inbox.notify_ci_success}, "
            f"pr_merged={cfg.inbox.notify_pr_merged}{digest_info})"
        )
    if cfg.general.workspace_roots:
        roots_str = [str(p) for p in cfg.general.workspace_roots]
        print(f"Workspace roots: {roots_str}")
    if cfg.general.prompts_dir:
        print(f"Prompts override dir: {cfg.general.prompts_dir}")
    for r in cfg.repos:
        local_info = f", local_path={r.local_path}" if r.local_path else ""
        print(f"  - repo: {r.repo_key} (protected={list(r.protected_branches)}{local_info})")
    return 0


def _cmd_parse(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    matches = [r for r in cfg.repos if r.slug == args.repo or r.repo_key == args.repo]
    if not matches:
        print(f"Error: repo '{args.repo}' not found in config", file=sys.stderr)
        return 2
    repo_cfg = matches[0]
    provider_cfg = cfg.providers[repo_cfg.provider]
    comment = Comment(
        id="dry-run",
        author=args.author,
        body=args.comment,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        issue_number=1,
    )
    parsed = parse_comment(comment, cfg, repo_cfg, provider_cfg)
    if parsed is None:
        print("IGNORED (author not allowed, bot marker present, or missing trigger prefix)")
        return 0
    print(
        f"backend={parsed.backend}, model_alias={parsed.model_alias}, "
        f"model_id={parsed.model_id}, effort={parsed.effort}, mode={parsed.mode}, "
        f"skip_permissions={parsed.skip_permissions}, deep={parsed.deep}, "
        f"lenses={list(parsed.lenses)}, is_control={parsed.is_control}, "
        f"instruction={parsed.instruction!r}"
    )
    return 0


def _resolve_bin_path(raw: str) -> str | None:
    """Resolve an executable path, expanding `~` before falling back to PATH lookup."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    expanded = Path(cleaned).expanduser()
    if expanded.is_file() and os.access(expanded, os.X_OK):
        return str(expanded)
    return shutil.which(cleaned)


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    ok = True
    git_path = shutil.which("git")
    print(f"git: {git_path or 'MISSING'}")
    if not git_path:
        ok = False

    for aname, acfg in cfg.agents.items():
        if acfg.is_api_backend:
            if acfg.api_key_env or acfg.api_key_keychain:
                try:
                    resolve_secret(
                        env_var=acfg.api_key_env,
                        keychain_service=acfg.api_key_keychain,
                        label=f"agent '{aname}'",
                    )
                    print(f"agent[{aname}] ({acfg.effective_type} @ {acfg.base_url}): OK")
                except ConfigError as exc:
                    print(f"agent[{aname}] ({acfg.effective_type}): FAILED ({exc})")
                    ok = False
            else:
                print(f"agent[{aname}] ({acfg.effective_type} @ {acfg.base_url}): OK (no key required)")
        else:
            path = _resolve_bin_path(acfg.bin)
            if not path:
                print(f"agent[{aname}] ({acfg.bin}): MISSING")
                ok = False
                continue
            if acfg.api_key_env or acfg.api_key_keychain:
                try:
                    resolve_secret(
                        env_var=acfg.api_key_env,
                        keychain_service=acfg.api_key_keychain,
                        label=f"agent '{aname}'",
                    )
                    print(f"agent[{aname}] ({acfg.bin}, api_key): {path}")
                except ConfigError as exc:
                    print(f"agent[{aname}] ({acfg.bin}): FAILED ({exc})")
                    ok = False
            else:
                print(f"agent[{aname}] ({acfg.bin}): {path}")

    for pname, pcfg in cfg.providers.items():
        if pcfg.tea_login:
            tea_path = shutil.which(pcfg.tea_bin)
            print(f"provider[{pname}] tea ({pcfg.tea_bin}): {tea_path or 'MISSING'}")
            if not tea_path:
                ok = False
                continue
        if pcfg.gh_auth:
            gh_path = shutil.which(pcfg.gh_bin)
            print(f"provider[{pname}] gh ({pcfg.gh_bin}): {gh_path or 'MISSING'}")
            if not gh_path:
                ok = False
                continue
        try:
            tok = resolve_token(pcfg)
            provider = create_provider(pcfg, tok)
            user = provider.check_auth()
            via = f", tea:{pcfg.tea_login}" if pcfg.tea_login else (", gh" if pcfg.gh_auth else "")
            print(f"provider[{pname}] ({pcfg.type}{via} @ {pcfg.base_url}): OK as @{user}")
        except Exception as exc:
            print(f"provider[{pname}]: FAILED ({exc})")
            ok = False

    for r in cfg.repos:
        if r.local_path is not None:
            try:
                git_marker = r.local_path / ".git"
                valid = r.local_path.is_dir() and (
                    git_marker.exists() or (r.local_path / "HEAD").is_file()
                )
            except OSError as exc:
                print(f"repo[{r.repo_key}] local_path: FAILED ({exc})")
                ok = False
                continue
            if valid:
                print(f"repo[{r.repo_key}] local_path: OK ({r.local_path})")
            else:
                print(f"repo[{r.repo_key}] local_path: MISSING or not a git repo ({r.local_path})")
                ok = False

    if cfg.general.workspace_roots:
        discovered = discover_workspace_repos(cfg.general.workspace_roots)
        names = [d.name for d in discovered]
        print(f"workspace_roots: discovered {len(names)} repo(s) ({', '.join(names)})")

    if cfg.weixin is not None and cfg.weixin.enabled:
        creds = load_weixin_credentials(cfg.weixin)
        if creds is not None:
            print(
                f"weixin[ClawBot]: OK (user_id={creds.user_id or 'any'}, base_url={creds.base_url})"
            )
        else:
            print(
                f"weixin[ClawBot]: NOT LOGGED IN (run `coding-bot weixin-login --config {args.config}`)"
            )
            ok = False

    if cfg.notifications.welink is not None:
        from coding_bot.channels.welink import redact_webhook_url, resolve_welink_webhook_url

        try:
            wl_url = resolve_welink_webhook_url(cfg.notifications.welink)
            print(f"notifications[welink]: OK ({redact_webhook_url(wl_url)})")
        except ConfigError as exc:
            print(f"notifications[welink]: FAILED ({exc})")
            ok = False

    if cfg.notifications.bark is not None:
        from coding_bot.channels.bark import (
            redact_bark_server_url,
            resolve_bark_device_key,
            resolve_bark_encryption_key,
        )

        try:
            resolve_bark_device_key(cfg.notifications.bark)
            enc_key = resolve_bark_encryption_key(cfg.notifications.bark)
            enc_desc = f", AES-{len(enc_key) * 8}-CBC" if enc_key is not None else ", plaintext"
            print(
                f"notifications[bark]: OK ({redact_bark_server_url(cfg.notifications.bark.server_url)}{enc_desc})"
            )
        except ConfigError as exc:
            print(f"notifications[bark]: FAILED ({exc})")
            ok = False

    hook_cfg = load_hook_config()
    if hook_cfg is not None:
        target_desc = (
            f"local:{hook_cfg.central_db_path}"
            if hook_cfg.is_local_central
            else f"ssh:{hook_cfg.bot_ssh_target}"
        )
        print(
            f"session-hook: OK (host_id={hook_cfg.host_id}, mode={hook_cfg.report_mode} -> {target_desc})"
        )

    return 0 if ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    daemon = CodingBotDaemon(cfg)

    def _on_signal(signum: int, _frame: object) -> None:
        logging.getLogger("coding_bot.cli").info("Received signal %d, shutting down...", signum)
        daemon.request_stop()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    daemon.run_forever()
    return 0


def _cmd_poll_once(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    daemon = CodingBotDaemon(cfg)
    try:
        count = daemon.poll_once()
        print(f"Polled once; enqueued {count} job(s).")
        daemon.drain_queues()
    finally:
        daemon.stop()
    return 0


def _cmd_gc(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    daemon = CodingBotDaemon(cfg, start_workers=False)
    try:
        stats = daemon.run_gc_once()
        print(
            f"GC complete: issues_checked={stats['issues_checked']}, "
            f"tasks_cleaned={stats['tasks_cleaned']}, "
            f"sessions_cleaned={stats['sessions_cleaned']}, "
            f"logs_deleted={stats['logs_deleted']}"
        )
    finally:
        daemon.stop()
    return 0


def _build_providers_best_effort(cfg: AppConfig) -> dict[str, object]:
    providers: dict[str, object] = {}
    for pname, pcfg in cfg.providers.items():
        try:
            tok = resolve_token(pcfg)
            providers[pname] = create_provider(pcfg, tok)
        except Exception as exc:
            logging.getLogger("coding_bot.cli").warning(
                "Skipping live status for provider '%s': %s", pname, exc
            )
    return providers


def _cmd_board(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.general.work_root / "state.db")
    try:
        providers = {} if args.no_remote else _build_providers_best_effort(cfg)
        board = BoardService(
            config=cfg,
            store=store,
            providers=providers,  # type: ignore[arg-type]
            cache_ttl_sec=0.0,
        )
        snap = board.get_snapshot(
            days=max(0, args.days),
            force_refresh=True,
            fetch_remote=not args.no_remote,
        )
        if args.json:
            print(json.dumps(snapshot_to_dict(snap), ensure_ascii=False, indent=2))
        else:
            print(format_board_text(snap, max_per_bucket=args.limit))
    finally:
        store.close()
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.poll:
        if cfg.inbox is None or not cfg.inbox.enabled:
            print("Inbox watcher is not enabled in config.toml ([inbox].enabled = true).", file=sys.stderr)
            return 1
        daemon = CodingBotDaemon(cfg, start_workers=False)
        try:
            assert daemon.inbox_watcher is not None
            emitted = daemon.inbox_watcher.poll_once()
            print(f"Inbox poll complete; emitted {emitted} alert(s).")
            rows = daemon.store.list_recent_inbox_events(limit=max(1, args.limit), only_notified=True)
            print(format_inbox_history_text(rows, bot_name=cfg.general.bot_name))
        finally:
            daemon.stop()
        return 0

    store = StateStore(cfg.general.work_root / "state.db")
    try:
        rows = store.list_recent_inbox_events(limit=max(1, args.limit), only_notified=True)
    finally:
        store.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(format_inbox_history_text(rows, bot_name=cfg.general.bot_name))
    return 0


def _cmd_digest(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db_path = cfg.general.work_root / "state.db"
    store = StateStore(db_path)
    ledger = SessionLedger(db_path)
    try:
        watcher = InboxWatcher(
            config=cfg,
            store=store,
            providers={},
            notifier=NullNotifier(),
            session_ledger=ledger,
        )
        digest_text = watcher.build_daily_digest(
            host_id=args.host or "",
            state=args.state or "all",
            repo_slug=args.repo or "",
        )
        print(digest_text)
        if args.send:
            channels = create_channels(cfg)
            notifier = compose_channel_notifier(channels)
            ev = ForgeEvent(
                event_type="daily_digest",
                repo_key="digest:daily",
                repo_slug="",
                issue_number=0,
                is_pr=False,
                item_title="",
                author="",
                summary=digest_text,
                dedupe_key=f"daily_digest:manual:{utc_now_iso()}",
                created_at=utc_now_iso(),
            )
            notifier.on_forge_event(ev)
            print("\nDigest sent to configured notification channels.")
    finally:
        ledger.close()
        store.close()
    return 0


def _cmd_usage(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.general.work_root / "state.db")
    try:
        daily = store.get_daily_usage()
    finally:
        store.close()
    agy_cfg = cfg.agents.get("agy")
    agy_bin = agy_cfg.bin if agy_cfg else "agy"
    report = fetch_agy_usage(agy_bin)
    print(
        format_quota_markdown(
            report,
            daily,
            max_daily_jobs=cfg.general.max_daily_jobs,
            max_daily_tokens=cfg.general.max_daily_tokens,
            warn_threshold_pct=cfg.general.quota_warn_threshold_pct,
        )
    )
    return 0


def _cmd_test_notify(args: argparse.Namespace) -> int:
    import time as _time

    cfg = load_config(args.config)
    channels = create_channels(cfg)
    notifier = compose_channel_notifier(channels)
    if isinstance(notifier, NullNotifier):
        notifier = create_notifier(cfg.notifications)
    if isinstance(notifier, NullNotifier):
        print(
            "Error: no active notification channel configured or token resolution failed.",
            file=sys.stderr,
        )
        return 1
    # Temporarily bypass throttling if TelegramNotifier so live edit can be verified immediately.
    if hasattr(notifier, "progress_interval_sec"):
        notifier.progress_interval_sec = 0  # type: ignore[attr-defined]
    snap_start = ProgressSnapshot(
        job_id="job-test-notify",
        bot_name=cfg.general.bot_name,
        repo_slug=cfg.repos[0].slug,
        issue_number=0,
        mode="test",
        backend=cfg.general.default_backend,
        model_id="connectivity-check",
        elapsed_sec=0.0,
        step_count=0,
        last_event="initialized (silent card)",
    )
    notifier.on_job_started(snap_start)
    _time.sleep(1.0)
    snap_prog = ProgressSnapshot(
        job_id="job-test-notify",
        bot_name=cfg.general.bot_name,
        repo_slug=cfg.repos[0].slug,
        issue_number=0,
        mode="test",
        backend=cfg.general.default_backend,
        model_id="connectivity-check",
        elapsed_sec=1.0,
        step_count=1,
        last_event="in-place card edit verified",
        total_tokens=42,
    )
    notifier.on_job_progress(snap_prog)
    _time.sleep(1.0)
    snap_done = ProgressSnapshot(
        job_id="job-test-notify",
        bot_name=cfg.general.bot_name,
        repo_slug=cfg.repos[0].slug,
        issue_number=0,
        mode="test",
        backend=cfg.general.default_backend,
        model_id="connectivity-check",
        elapsed_sec=2.0,
        step_count=2,
        last_event="completed",
        total_tokens=42,
    )
    notifier.on_job_finished(
        snap_done,
        status="succeeded",
        summary="Telegram live status card & audible finish ping OK!",
    )
    print("Notification test sent (start -> in-place progress edit -> finished).")
    return 0


def _cmd_weixin_login(args: argparse.Namespace) -> int:
    import time as _time

    cfg = load_config(args.config)
    api_base = (
        cfg.weixin.api_base_url if cfg.weixin is not None else "https://ilinkai.weixin.qq.com"
    )
    creds_path = (
        cfg.weixin.credentials_path
        if cfg.weixin is not None
        else (cfg.general.work_root / "weixin-auth.json")
    )
    keychain_svc = cfg.weixin.bot_token_keychain if cfg.weixin is not None else ""
    channel_ver = cfg.weixin.channel_version if cfg.weixin is not None else "1.0.2"

    client = WeixinILinkClient(base_url=api_base, channel_version=channel_ver)
    qrcode_tok, img_url = client.fetch_qrcode()
    print("=== WeChat ClawBot QR Login ===")
    print("请使用手机微信（8.0.70+，已启用 设置 -> 插件 -> 微信 ClawBot）扫描下方二维码：")
    print(render_qr_to_terminal(img_url))
    if not shutil.which("qrencode"):
        print("(提示: `brew install qrencode` 可在终端直接渲染二维码图形)")

    deadline = _time.monotonic() + 300.0
    while _time.monotonic() < deadline:
        status_data = client.poll_qrcode_status(qrcode_tok)
        status = str(status_data.get("status") or "").lower()
        if status == "confirmed":
            bot_token = str(status_data.get("bot_token") or "").strip()
            if not bot_token:
                print(f"Error: login confirmed but bot_token missing: {status_data}", file=sys.stderr)
                return 1
            resolved_base = str(status_data.get("baseurl") or api_base).strip().rstrip("/")
            bot_id = str(status_data.get("ilink_bot_id") or status_data.get("bot_id") or "").strip()
            user_id = str(status_data.get("ilink_user_id") or status_data.get("user_id") or "").strip()
            creds = WeixinCredentials(
                bot_token=bot_token,
                base_url=resolved_base or api_base,
                bot_id=bot_id,
                user_id=user_id,
            )
            save_weixin_credentials(creds, creds_path, keychain_service=keychain_svc)
            print(f"✅ 微信 ClawBot 登录成功！已保存凭据至 {creds_path}")
            if user_id:
                print(f"   绑定 user_id: {user_id}")
            if bot_id:
                print(f"   绑定 bot_id:  {bot_id}")
            return 0
        if status == "expired":
            print("Error: 二维码已过期，请重新运行 `coding-bot weixin-login`。", file=sys.stderr)
            return 1
        if status == "scaned":
            print("已扫码，请在手机微信上点击确认...")
        _time.sleep(2.0)

    print("Error: 登录超时，请重试。", file=sys.stderr)
    return 1


def _toml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _prompt_with_default(prompt_label: str, default: str) -> str:
    entered = input(f"{prompt_label} [{default}]: ").strip()
    return entered or default


def _cmd_init(args: argparse.Namespace) -> int:
    out_path = Path(args.output).expanduser()
    if out_path.exists() and not args.force:
        print(
            f"Error: {out_path} already exists (pass --force to overwrite).",
            file=sys.stderr,
        )
        return 1

    if args.defaults:
        bot_name = "Coding Bot"
        triggers = ["@coding-bot", "@bot"]
        work_root = "~/.coding-bot"
        workspace_root = "~/work"
        forge_type = "gitea"
        provider_name = "my_gitea"
        base_url = "https://gitea.example.com"
        username = "your-username"
        auth_line = 'token_env = "CODING_BOT_TOKEN"'
        repo_slug = "org/repo"
        local_path = ""
        backend = "agy"
    else:
        print("=== coding-bot Interactive Setup ===")
        bot_name = _prompt_with_default("Bot display name (e.g. Coding Bot)", "Coding Bot")
        raw_triggers = _prompt_with_default(
            "Trigger prefixes (comma-separated)", "@coding-bot,@bot"
        )
        triggers = [t.strip() for t in raw_triggers.split(",") if t.strip()] or ["@coding-bot"]
        work_root = _prompt_with_default("Runtime work_root directory", "~/.coding-bot")
        workspace_root = _prompt_with_default(
            "Workspace root for dynamic sibling repo discovery (blank to disable)", "~/work"
        )
        forge_type = _prompt_with_default("Git forge type (gitea / github)", "gitea").lower()
        if forge_type not in ("gitea", "github"):
            forge_type = "gitea"
        provider_name = _prompt_with_default("Provider config key", f"my_{forge_type}")
        default_url = (
            "https://api.github.com" if forge_type == "github" else "https://gitea.example.com"
        )
        base_url = _prompt_with_default("Forge base URL", default_url)
        username = _prompt_with_default("Allowed username (whitelist)", "your-username")
        if forge_type == "gitea":
            tea_login = _prompt_with_default("tea CLI login name (blank to use token_env)", "")
            auth_line = (
                f"tea_login = {_toml_quote(tea_login)}\ntea_bin = \"tea\""
                if tea_login
                else 'token_env = "CODING_BOT_TOKEN"'
            )
        else:
            auth_line = 'token_env = "CODING_BOT_GITHUB_TOKEN"'
        repo_slug = _prompt_with_default("Watched repository (owner/repo)", "org/repo")
        local_path = _prompt_with_default(
            "Optional local checkout path (blank for bare mirror)", ""
        )
        backend = _prompt_with_default("Default CLI backend (agy / claude / codex)", "agy").lower()
        if backend not in ("agy", "claude", "codex"):
            backend = "agy"

    triggers_toml = ", ".join(_toml_quote(t) for t in triggers)
    ws_roots_toml = f"[{_toml_quote(workspace_root)}]" if workspace_root else "[]"
    local_path_line = f"local_path = {_toml_quote(local_path)}\n" if local_path else ""

    agent_blocks = {
        "agy": (
            "[agents.agy]\n"
            'bin = "agy"\n'
            'default_model = "neon"\n\n'
            "[agents.agy.model_aliases]\n"
            'neon = "gemini-4-neon-high"\n'
            'neon-medium = "gemini-4-neon-medium"\n'
            'carbon = "gemini-4-carbon-high"\n'
        ),
        "claude": (
            "[agents.claude]\n"
            'bin = "claude"\n'
            'default_model = "sonnet"\n'
            "max_budget_usd = 5.0\n\n"
            "[agents.claude.model_aliases]\n"
            'sonnet = "sonnet"\n'
            'opus = "opus"\n'
            'haiku = "haiku"\n'
        ),
        "codex": (
            "[agents.codex]\n"
            'bin = "codex"\n'
            'default_model = "gpt5"\n\n'
            "[agents.codex.model_aliases]\n"
            'gpt5 = "gpt-5"\n'
            'o3 = "o3"\n'
        ),
    }

    content = (
        "# coding-bot configuration (generated by `coding-bot init`)\n\n"
        "[general]\n"
        f"bot_name = {_toml_quote(bot_name)}\n"
        f"triggers = [{triggers_toml}]\n"
        'reply_marker = "<!-- coding-bot -->"\n'
        'branch_prefix = "coding-bot"\n'
        "poll_interval_sec = 15\n"
        f"default_backend = {_toml_quote(backend)}\n"
        'default_effort = "high"\n'
        "default_timeout_sec = 900\n"
        f"work_root = {_toml_quote(work_root)}\n"
        f"workspace_roots = {ws_roots_toml}\n"
        '# prompts_dir = "~/.coding-bot/prompts"\n'
        "skip_permissions_on_write = true\n"
        "gc_interval_sec = 600\n"
        "log_retention_days = 14\n"
        'session_cleanup = "delete"\n'
        "confidence_threshold = 80\n"
        "git_clone_timeout_sec = 1800\n\n"
        "[general.mode_defaults.ask]\n"
        'effort = "medium"\n'
        "timeout_sec = 600\n\n"
        "[general.mode_defaults.review]\n"
        'effort = "high"\n'
        "timeout_sec = 900\n\n"
        "[general.mode_defaults.debug]\n"
        'effort = "high"\n'
        "timeout_sec = 900\n\n"
        "[general.mode_defaults.plan]\n"
        'effort = "high"\n'
        "timeout_sec = 900\n\n"
        "[general.mode_defaults.fix]\n"
        'effort = "high"\n'
        "timeout_sec = 900\n\n"
        "[general.mode_defaults.dev]\n"
        'effort = "high"\n'
        "timeout_sec = 1200\n\n"
        f"[providers.{provider_name}]\n"
        f"type = {_toml_quote(forge_type)}\n"
        f"base_url = {_toml_quote(base_url)}\n"
        f"allowed_users = [{_toml_quote(username)}]\n"
        f"{auth_line}\n"
        'draft_title_prefix = "WIP: "\n\n'
        "[[repos]]\n"
        f"provider = {_toml_quote(provider_name)}\n"
        f"slug = {_toml_quote(repo_slug)}\n"
        f"{local_path_line}"
        'protected_branches = ["main", "master", "release/*"]\n'
        "allow_push_others_pr = false\n\n"
        f"{agent_blocks[backend]}"
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(f"Wrote config to {out_path}")
    return 0


def _cmd_render_plist(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser().resolve()
    cfg = load_config(cfg_path)
    workdir = Path.cwd().resolve()
    # Keep sys.executable path un-resolved so Homebrew symlink (/opt/homebrew/bin/python3.12)
    # survives minor Python patch upgrades instead of pinning a Cellar version path.
    python_bin = str(Path(sys.executable))
    home_dir = str(Path.home())
    raw_path = os.environ.get(
        "PATH",
        "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    )
    # Strip ephemeral per-shell fnm_multishells entries so launchd PATH stays valid across reboots.
    env_path = os.pathsep.join(
        seg for seg in raw_path.split(os.pathsep) if seg and "fnm_multishells" not in seg
    )
    logs_dir = cfg.general.work_root / "logs"

    env_vars: list[tuple[str, str]] = [
        ("HOME", home_dir),
        ("PATH", env_path),
        ("PYTHONUNBUFFERED", "1"),
    ]
    for passthrough_key in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "GOPATH",
        "GOMODCACHE",
        "GOCACHE",
        "PNPM_HOME",
        "FNM_DIR",
        "npm_config_cache",
        "pnpm_config_store_dir",
        "PIP_CACHE_DIR",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "XDG_CACHE_HOME",
        "HOMEBREW_CACHE",
    ):
        val = os.environ.get(passthrough_key)
        if val:
            env_vars.append((passthrough_key, val))

    env_xml = "\n".join(
        f"    <key>{html.escape(k)}</key>\n    <string>{html.escape(v)}</string>"
        for k, v in env_vars
    )
    plist_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "  <key>Label</key>\n"
        f"  <string>{html.escape(args.label)}</string>\n\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"    <string>{html.escape(python_bin)}</string>\n"
        "    <string>-m</string>\n"
        "    <string>coding_bot</string>\n"
        "    <string>run</string>\n"
        "    <string>--config</string>\n"
        f"    <string>{html.escape(str(cfg_path))}</string>\n"
        "  </array>\n\n"
        "  <key>WorkingDirectory</key>\n"
        f"  <string>{html.escape(str(workdir))}</string>\n\n"
        "  <key>EnvironmentVariables</key>\n"
        "  <dict>\n"
        f"{env_xml}\n"
        "  </dict>\n\n"
        "  <key>RunAtLoad</key>\n"
        "  <true/>\n"
        "  <key>KeepAlive</key>\n"
        "  <true/>\n\n"
        "  <key>StandardOutPath</key>\n"
        f"  <string>{html.escape(str(logs_dir / 'launchd-stdout.log'))}</string>\n"
        "  <key>StandardErrorPath</key>\n"
        f"  <string>{html.escape(str(logs_dir / 'launchd-stderr.log'))}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )

    if args.output:
        out_path = Path(args.output).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(plist_xml, encoding="utf-8")
        print(f"Wrote launchd plist to {out_path}")
    else:
        print(plist_xml)
    return 0


def _cmd_install_service(args: argparse.Namespace) -> int:
    """Render a cross-platform background service manifest (launchd / systemd / Windows)."""
    plat = (args.platform or "auto").strip().lower()
    if plat == "auto":
        if sys.platform == "darwin":
            plat = "macos"
        elif sys.platform == "win32":
            plat = "windows"
        else:
            plat = "linux"

    if plat == "macos":
        return _cmd_render_plist(args)

    cfg_path = Path(args.config).expanduser().resolve()
    cfg = load_config(cfg_path)
    workdir = Path(__file__).resolve().parent.parent
    python_bin = sys.executable

    if plat == "linux":
        unit = (
            "[Unit]\n"
            "Description=coding-bot 24/7 Git Coding Agent Daemon\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={workdir}\n"
            f"ExecStart={python_bin} -u -m coding_bot run --config {cfg_path}\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        if args.output:
            out_path = Path(args.output).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(unit, encoding="utf-8")
            print(f"Wrote systemd user service to {out_path}")
        else:
            print(unit)
        return 0

    if plat == "windows":
        logs_dir = cfg.general.work_root / "logs"
        ps_script = (
            "# Register coding-bot as a Windows Scheduled Task (runs at logon)\n"
            f"$Action = New-ScheduledTaskAction -Execute '{python_bin}' "
            f"-Argument '-u -m coding_bot run --config \"{cfg_path}\"' "
            f"-WorkingDirectory '{workdir}'\n"
            "$Trigger = New-ScheduledTaskTrigger -AtLogOn\n"
            "$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)\n"
            f"Register-ScheduledTask -TaskName '{args.label}' -Action $Action "
            "-Trigger $Trigger -Settings $Settings -Force\n"
            f"# Logs directory: {logs_dir}\n"
        )
        if args.output:
            out_path = Path(args.output).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(ps_script, encoding="utf-8")
            print(f"Wrote Windows Scheduled Task script to {out_path}")
        else:
            print(ps_script)
        return 0

    print(f"Error: unsupported platform '{plat}'", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coding-bot", description="24/7 personal Git coding agent daemon"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in (
        "run",
        "poll-once",
        "check-config",
        "doctor",
        "gc",
        "usage",
        "test-notify",
        "weixin-login",
    ):
        p = sub.add_parser(name)
        p.add_argument("--config", default=str(Path("config.toml")), help="Path to config.toml")

    p_board = sub.add_parser("board", help="Show live task board (Issue/PR state & CI blockers)")
    p_board.add_argument("--config", default=str(Path("config.toml")), help="Path to config.toml")
    p_board.add_argument("--days", type=int, default=14, help="Lookback window in days (0 = all)")
    p_board.add_argument("--limit", type=int, default=30, help="Max items to print in text mode")
    p_board.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_board.add_argument(
        "--no-remote", action="store_true", help="Skip live Gitea/GitHub API status queries"
    )

    p_inbox = sub.add_parser("inbox", help="Show recent high-signal Gitea/GitHub alerts or poll once")
    p_inbox.add_argument("--config", default=str(Path("config.toml")), help="Path to config.toml")
    p_inbox.add_argument("--limit", type=int, default=15, help="Max recent events to display")
    p_inbox.add_argument("--poll", action="store_true", help="Run one inbox PR/review/CI poll pass now")
    p_inbox.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_digest = sub.add_parser(
        "digest", help="Print (or push via --send) the daily PR summary with cleanup & resume hints"
    )
    p_digest.add_argument("--config", default=str(Path("config.toml")), help="Path to config.toml")
    p_digest.add_argument(
        "--state",
        default="all",
        choices=["all", "open", "merged"],
        help="Filter PR state section: all (default), open, or merged",
    )
    p_digest.add_argument("--repo", default="", help="Optional repository name or owner/repo filter")
    p_digest.add_argument("--host", default="", help="Optional machine host_id filter")
    p_digest.add_argument(
        "--send", action="store_true", help="Push the digest through configured notification channels"
    )

    p_parse = sub.add_parser("parse", help="Test parsing a comment locally")
    p_parse.add_argument("--config", default="config.toml", help="Path to config.toml")
    p_parse.add_argument("--repo", required=True, help="Repo slug or provider:slug")
    p_parse.add_argument("--author", required=True, help="Comment author login")
    p_parse.add_argument("comment", help="Raw comment text")

    p_init = sub.add_parser("init", help="Generate a customized config.toml")
    p_init.add_argument("--output", default="config.toml", help="Output config path")
    p_init.add_argument("--defaults", action="store_true", help="Write defaults without prompting")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")

    p_install = sub.add_parser(
        "install",
        help="Install Git session tracking hooks or background daemon service manifests",
    )
    install_sub = p_install.add_subparsers(dest="install_command", required=True)
    configure_install_git_hook_parser(
        install_sub.add_parser(
            "git-hook",
            help="Install global chained pre-push hook (supports local & remote SSH modes)",
        )
    )
    p_svc = install_sub.add_parser(
        "service",
        help="Generate a background service manifest (macOS launchd / Linux systemd / Windows)",
    )
    p_svc.add_argument("--config", default="config.toml", help="Path to config.toml")
    p_svc.add_argument(
        "--platform",
        default="auto",
        choices=["auto", "macos", "linux", "windows"],
        help="Target OS service manager (default: auto-detect)",
    )
    p_svc.add_argument("--label", default="com.user.coding-bot", help="Service/task name label")
    p_svc.add_argument("--output", default="", help="Optional output file path (stdout if omitted)")

    p_plist = sub.add_parser("render-plist", help="Alias for `coding-bot install service --platform macos`")
    p_plist.add_argument("--config", default="config.toml", help="Path to config.toml")
    p_plist.add_argument("--label", default="com.user.coding-bot", help="launchd service label")
    p_plist.add_argument("--output", default="", help="Optional output .plist path (stdout if omitted)")

    register_session_subcommands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    try:
        if args.command == "check-config":
            return _cmd_check_config(args)
        if args.command == "parse":
            return _cmd_parse(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "poll-once":
            return _cmd_poll_once(args)
        if args.command == "gc":
            return _cmd_gc(args)
        if args.command == "usage":
            return _cmd_usage(args)
        if args.command == "board":
            return _cmd_board(args)
        if args.command == "inbox":
            return _cmd_inbox(args)
        if args.command == "digest":
            return _cmd_digest(args)
        if args.command == "test-notify":
            return _cmd_test_notify(args)
        if args.command == "weixin-login":
            return _cmd_weixin_login(args)
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "render-plist":
            return _cmd_render_plist(args)
        if args.command == "install":
            if args.install_command == "service":
                return _cmd_install_service(args)
            return dispatch_session_command(args)
        if args.command in ("session", "sessions", "attach", "watch"):
            return dispatch_session_command(args)
        return 2
    except (ConfigError, CommandParseError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
