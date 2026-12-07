"""CLI commands and text formatting for `coding-bot session ...` and `coding-bot attach`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from coding_bot.notifier import FORGE_EVENT_LABELS
from coding_bot.sessions.adapters import detect_active_session
from coding_bot.sessions.attach import build_attach_plan, resolve_local_host_id
from coding_bot.sessions.hook import (
    DEFAULT_HOOK_CONFIG_PATH,
    DEFAULT_HOOKS_DIR,
    install_global_pre_push_hook,
    load_hook_config,
    save_hook_config,
    verify_bidirectional_ssh,
)
from coding_bot.sessions.ledger import (
    SessionLedger,
    is_network_git_remote,
    is_temp_directory,
    parse_repo_slug_from_remote,
)
from coding_bot.sessions.models import HookConfig, PushRecord, TrackedBranch
from coding_bot.sessions.sync import SessionSyncService
from coding_bot.sessions.transport import TransportError
from coding_bot.store import StateStore

ZERO_SHA = "0" * 40


def format_sessions_text(
    items: list[TrackedBranch],
    *,
    used_fallback: bool = False,
) -> str:
    """Format tracked PR/branch sessions concisely for terminal, WeChat, and WeLink."""
    if not items:
        return "暂无已登记的 PR/分支会话记录（执行 `coding-bot session install-hook` 启用自动采集）。"
    lines: list[str] = []
    if used_fallback:
        lines.append("⚠️ 中心台账离线，以下为本机备份记录：")
    lines.append(f"🧭 PR/分支会话台账（共 {len(items)} 条，按最新活跃排序）：")
    for idx, item in enumerate(items, 1):
        latest = item.latest_session
        ref = item.display_ref
        state = f" [{item.pr_state}]" if item.pr_state else ""
        title_part = f" — {item.pr_title[:42]}" if item.pr_title else ""
        lines.append(f"{idx}. {ref}{state}{title_part}")
        lines.append(f"   分支：{item.branch} | 更新：{item.updated_at}")
        if latest is not None:
            sid_short = latest.session_id[:10] if latest.session_id else "-"
            name_part = f"「{latest.session_name[:40]}」" if latest.session_name else ""
            extra = f"（共 {len(item.sessions)} 个会话）" if len(item.sessions) > 1 else ""
            lines.append(
                f"   来源：{latest.host_id} · {latest.client_id} · {sid_short} {name_part}{extra}".rstrip()
            )
            if latest.cwd:
                lines.append(f"   目录：{latest.cwd}")
    return "\n".join(lines)


def _git_current_commit_subject(cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "log", "-1", "--pretty=%s"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_remote_url(cwd: Path, remote_name: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", remote_name or "origin"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _parse_pre_push_stdin(raw: str) -> list[tuple[str, str]]:
    """Parse Git pre-push stdin lines into `[(branch_name, local_sha), ...]` (branches only)."""
    pushes: list[tuple[str, str]] = []
    for line in raw.splitlines():
        parts = line.strip().split()
        if len(parts) < 4:
            continue
        local_ref, local_sha, remote_ref, _remote_sha = parts[:4]
        if local_sha == ZERO_SHA or local_ref == "(delete)":
            continue
        # Only track real branches (`refs/heads/*`); ignore tags, notes, and `refs/pull/*`.
        if remote_ref.startswith("refs/heads/"):
            branch = remote_ref[len("refs/heads/") :]
        elif local_ref.startswith("refs/heads/") and not remote_ref.startswith("refs/"):
            branch = local_ref[len("refs/heads/") :]
        else:
            continue
        if branch:
            pushes.append((branch, local_sha))
    return pushes


def _resolve_effective_hook_config(
    hook_config_path: str,
    db_override: str = "",
) -> HookConfig:
    loaded = load_hook_config(Path(hook_config_path))
    if loaded is not None:
        if db_override:
            return HookConfig(
                host_id=loaded.host_id,
                ssh_target=loaded.ssh_target,
                report_mode="local",
                local_db_path=loaded.local_db_path,
                central_db_path=Path(db_override).expanduser(),
                bot_ssh_target=loaded.bot_ssh_target,
                bot_cli_cmd=loaded.bot_cli_cmd,
                default_client=loaded.default_client,
                timeout_sec=loaded.timeout_sec,
            )
        return loaded
    return HookConfig(
        host_id=socket.gethostname(),
        report_mode="local",
        central_db_path=Path(db_override or "~/.coding-bot/state.db").expanduser(),
    )


def _default_host_label() -> str:
    raw = socket.gethostname().strip()
    return raw.split(".")[0] if raw else "local"


def _prompt_with_default(prompt_text: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt_text}{suffix}: ").strip()
    except EOFError:
        return default
    return answer or default


def _cmd_install_hook(args: argparse.Namespace) -> int:
    raw_mode = (args.mode or "").strip().lower()
    raw_label = (args.label or "").strip()
    raw_bot_host = (args.bot_host or "").strip()
    raw_ssh_target = (args.ssh_target or "").strip()

    interactive = bool(getattr(args, "interactive", False))
    if (
        not interactive
        and not getattr(args, "yes", False)
        and not raw_mode
        and not raw_label
        and not raw_bot_host
        and sys.stdin.isatty()
    ):
        interactive = True

    if interactive:
        default_lbl = raw_label or _default_host_label()
        raw_label = _prompt_with_default("Machine label (host_id)", default_lbl)
        if not raw_bot_host and not raw_mode:
            raw_bot_host = _prompt_with_default(
                "Central coding-bot SSH host (leave empty if this machine runs coding-bot)",
                "",
            )
        if not raw_mode:
            raw_mode = "ssh" if raw_bot_host else "local"
        if not raw_ssh_target:
            raw_ssh_target = _prompt_with_default(
                "SSH alias for other hosts to reach this machine",
                raw_label,
            )

    mode = raw_mode or ("ssh" if raw_bot_host else "local")
    if mode not in ("local", "ssh"):
        print("Error: --mode must be 'local' or 'ssh'", file=sys.stderr)
        return 1
    if mode == "ssh" and not raw_bot_host:
        print("Error: --bot-host is required when --mode ssh", file=sys.stderr)
        return 1

    host_id = raw_label or _default_host_label()
    ssh_target = raw_ssh_target or host_id
    cfg = HookConfig(
        host_id=host_id,
        ssh_target=ssh_target,
        report_mode=mode,
        local_db_path=Path(args.local_db).expanduser(),
        central_db_path=Path(args.central_db).expanduser(),
        bot_ssh_target=raw_bot_host,
        bot_cli_cmd=(args.bot_cli_cmd or "python3 -m coding_bot").strip(),
        default_client=(args.default_client or "").strip(),
        timeout_sec=max(2, int(args.timeout)),
    )

    if mode == "ssh" and not args.skip_check:
        fwd_ok, rev_ok, messages = verify_bidirectional_ssh(cfg)
        for msg in messages:
            print(msg)
        if not fwd_ok:
            print("Aborting: cannot reach central coding-bot host over SSH.", file=sys.stderr)
            return 1
        if not rev_ok and not args.allow_one_way:
            print(
                "Aborting: reverse SSH check failed (re-run with --allow-one-way for push-only mode).",
                file=sys.stderr,
            )
            return 1

    cfg_path = save_hook_config(cfg, Path(args.hook_config))
    hook_path = install_global_pre_push_hook(
        hook_config_path=cfg_path,
        hooks_dir=Path(args.hooks_dir),
        configure_git_global=not args.no_git_global,
    )
    print(f"Saved hook config: {cfg_path}")
    print(f"Installed chained pre-push hook: {hook_path}")
    if not args.no_git_global:
        print(f"Configured git global core.hooksPath = {hook_path.parent}")
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config)
    cwd = Path(args.cwd or os.getcwd()).resolve()
    remote_url = (args.remote_url or "").strip() or _git_remote_url(cwd, args.remote_name)

    # Skip unit-test temp directories and local-filesystem bare repos unless explicitly forced.
    if not getattr(args, "allow_local_remote", False):
        if is_temp_directory(cwd) or not is_network_git_remote(remote_url):
            return 0

    repo_slug = (args.repo_slug or "").strip() or parse_repo_slug_from_remote(remote_url)
    if not repo_slug:
        repo_slug = cwd.name

    pushes: list[tuple[str, str]] = []
    if args.branch:
        pushes.append((args.branch.strip(), (args.sha or "").strip()))
    else:
        stdin_raw = sys.stdin.read()
        pushes = _parse_pre_push_stdin(stdin_raw)

    if not pushes:
        return 0

    commit_subject = _git_current_commit_subject(cwd)
    sync = SessionSyncService(cfg)
    for branch, sha in pushes:
        detected = detect_active_session(
            cwd,
            branch,
            commit_subject=commit_subject,
            default_client=cfg.default_client,
        )
        rec = PushRecord(
            repo_slug=repo_slug,
            branch=branch,
            head_sha=sha,
            host_id=cfg.host_id,
            ssh_target=cfg.ssh_target,
            client_id=detected.client_id,
            session_id=detected.session_id,
            session_name=detected.session_name,
            cwd=detected.cwd or str(cwd),
            resumable=detected.resumable,
            remote_url=remote_url,
        )
        sync.record_local_and_sync(rec)
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps({"ingested": 0}))
        return 0
    payload = json.loads(raw)
    items = payload if isinstance(payload, list) else [payload]
    ledger = SessionLedger(Path(args.db).expanduser())
    try:
        count = 0
        for item in items:
            if isinstance(item, dict):
                rec = PushRecord.from_dict(item)
                if rec.repo_slug and rec.branch:
                    ledger.record_push(rec, mark_synced=True, is_sync_replay=True)
                    count += 1
        print(json.dumps({"ingested": count}))
        return 0
    finally:
        ledger.close()


def _cmd_ping(args: argparse.Namespace) -> int:
    ledger = SessionLedger(Path(args.db).expanduser())
    try:
        print(f"ok:{socket.gethostname()}:{ledger.db_path}")
        return 0
    finally:
        ledger.close()


def _cmd_query_json(args: argparse.Namespace) -> int:
    ledger = SessionLedger(Path(args.db).expanduser())
    try:
        if args.target:
            found = ledger.find_branch(args.target)
            items = [found] if found is not None else []
        else:
            items = ledger.list_branches(
                repo_slug=args.repo or "",
                host_id=args.host or "",
                pr_only=bool(getattr(args, "prs", False)),
                open_only=bool(getattr(args, "open_only", False)),
                limit=max(1, args.limit),
            )
        print(json.dumps([it.to_dict() for it in items], ensure_ascii=False))
        return 0
    finally:
        ledger.close()


def _cmd_inbox_json(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.db).expanduser())
    try:
        events = store.list_inbox_events_since(
            since_id=max(0, int(args.since_id)),
            repo_slug=args.repo or "",
            limit=max(1, int(args.limit)),
            only_notified=True,
        )
        print(json.dumps(events, ensure_ascii=False))
        return 0
    finally:
        store.close()


def _cmd_prune(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config, db_override=args.db or "")
    target_db = Path(args.db).expanduser() if args.db else cfg.central_db_path
    total_removed = 0
    ledger = SessionLedger(target_db)
    try:
        removed = ledger.prune_local_noise()
        total_removed += removed
        print(f"Pruned {removed} non-network/temp record(s) from {target_db}")
    finally:
        ledger.close()

    if not args.db and not cfg.is_local_central and cfg.local_db_path.is_file():
        local_ledger = SessionLedger(cfg.local_db_path)
        try:
            removed_local = local_ledger.prune_local_noise()
            total_removed += removed_local
            print(f"Pruned {removed_local} non-network/temp record(s) from {cfg.local_db_path}")
        finally:
            local_ledger.close()
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config)
    sync = SessionSyncService(cfg)
    synced = sync.sync_pending(limit=max(1, args.limit))
    print(f"Synced {synced} pending session record(s).")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config, db_override=args.db or "")
    sync = SessionSyncService(cfg)
    host_filter = args.host or ""
    if getattr(args, "mine", False) and not host_filter:
        host_filter = cfg.host_id
    try:
        items, used_fallback = sync.query_branches(
            repo_slug=args.repo or "",
            host_id=host_filter,
            pr_only=bool(getattr(args, "prs", False)),
            open_only=bool(getattr(args, "open_only", False)),
            limit=max(1, args.limit),
        )
    except TransportError as exc:
        print(f"Error querying session ledger: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "used_local_fallback": used_fallback,
                    "items": [it.to_dict() for it in items],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(format_sessions_text(items, used_fallback=used_fallback))
    return 0


def _format_watch_row(item: TrackedBranch) -> str:
    latest = item.latest_session
    host_label = latest.host_id if latest is not None else "unknown"
    client_label = latest.client_id if latest is not None else "-"
    repo_short = item.repo_slug.rsplit("/", 1)[-1]
    ref = f"{repo_short} #{item.pr_number}" if item.pr_number is not None else f"{repo_short}:{item.branch}"
    state = (item.pr_state or "branch").strip().lower()
    title_part = f" — {item.pr_title[:48]}" if item.pr_title else ""
    return f"  {ref} {state} {host_label} [{client_label}] ({item.branch}){title_part}"


def _watch_item_key(item: TrackedBranch) -> str:
    if item.pr_number is not None:
        return f"pr:{item.repo_slug.lower()}:{item.pr_number}"
    return f"br:{item.repo_slug.lower()}:{item.branch}"


def _watch_item_sig(item: TrackedBranch) -> tuple[str, int | None, str, str, str]:
    latest = item.latest_session
    return (
        (item.pr_state or "").strip().lower(),
        item.pr_number,
        latest.last_head_sha if latest else "",
        latest.host_id if latest else "unknown",
        item.updated_at,
    )


def _format_watch_delta(
    item: TrackedBranch,
    prev: tuple[str, int | None, str, str, str] | None,
    *,
    now_hhmmss: str,
) -> str:
    latest = item.latest_session
    host_label = latest.host_id if latest is not None else "unknown"
    repo_short = item.repo_slug.rsplit("/", 1)[-1]
    ref = f"{repo_short} #{item.pr_number}" if item.pr_number is not None else f"{repo_short}:{item.branch}"
    state = (item.pr_state or "branch").strip().lower()
    prev_state = prev[0] if prev is not None else ""

    if prev is None:
        title_s = f" — {item.pr_title[:50]}" if item.pr_title else ""
        return f"[{now_hhmmss}] 🆕 {ref} {state} {host_label}{title_s}"
    if state != prev_state and state == "merged":
        return f"[{now_hhmmss}] 🎉 {ref} merged {host_label} (branch: {item.branch} · 可关闭终端会话)"
    if state != prev_state and state == "closed":
        return f"[{now_hhmmss}] 🔒 {ref} closed {host_label} (branch: {item.branch})"
    if state != prev_state:
        return f"[{now_hhmmss}] 🔀 {ref} {prev_state or 'branch'}->{state} {host_label}"
    sha_short = latest.last_head_sha[:7] if (latest and latest.last_head_sha) else ""
    name_s = f" 「{latest.session_name[:36]}」" if (latest and latest.session_name) else ""
    sha_part = f" push {sha_short}" if sha_short else " updated"
    return f"[{now_hhmmss}] 🔄 {ref} {state} {host_label}{sha_part}{name_s}"


_DESKTOP_NOTIFY_EVENT_TYPES = frozenset(
    {
        "pr_merged",
        "pr_closed",
        "ci_failed",
        "approval_blocked",
        "review_changes",
        "review_requested",
        "mention",
        "daily_digest",
    }
)


def _escape_applescript_str(text: str) -> str:
    clean = " ".join((text or "").splitlines()).strip()
    return clean.replace("\\", "\\\\").replace('"', '\\"')


def send_desktop_notification(
    title: str,
    body: str,
    *,
    subtitle: str = "",
) -> bool:
    """Best-effort native desktop notification (macOS osascript / Linux notify-send)."""
    title_s = (title or "coding-bot").strip()[:120]
    body_s = (body or "").strip()[:240]
    if not body_s:
        return False
    try:
        if sys.platform == "darwin":
            script = (
                f'display notification "{_escape_applescript_str(body_s)}" '
                f'with title "{_escape_applescript_str(title_s)}"'
            )
            if subtitle.strip():
                script += f' subtitle "{_escape_applescript_str(subtitle.strip()[:120])}"'
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.returncode == 0
        if shutil.which("notify-send"):
            full_title = f"{title_s} — {subtitle.strip()}" if subtitle.strip() else title_s
            proc = subprocess.run(
                ["notify-send", full_title, body_s],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def _format_watch_inbox_event(ev: dict[str, Any], *, now_hhmmss: str = "") -> str:
    """Format one persisted inbox_events record cleanly for live terminal streaming."""
    ev_type = str(ev.get("event_type") or "")
    label = FORGE_EVENT_LABELS.get(ev_type, f"🔔 [{ev_type}]")
    ts = now_hhmmss
    if not ts:
        raw_ts = str(ev.get("created_at") or "")
        ts = raw_ts[11:19] if len(raw_ts) >= 19 else raw_ts
    prefix = f"[{ts}] " if ts else ""

    if ev_type == "daily_digest":
        summary = str(ev.get("summary") or "").strip()
        return f"{prefix}{summary}" if summary else f"{prefix}{label}"

    repo_key = str(ev.get("repo_key") or "")
    repo_slug = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
    repo_short = repo_slug.rsplit("/", 1)[-1] if repo_slug else ""
    num = int(ev.get("issue_number") or 0)
    ref = f"{repo_short} #{num}" if (repo_short and num > 0) else (repo_short or "")
    summary = str(ev.get("summary") or "").strip()
    summary_first = summary.splitlines()[0] if summary else ""
    head = f"{prefix}{label}"
    if ref:
        head += f" {ref}"
    if summary_first:
        head += f" — {summary_first[:120]}"

    lines = [head]
    details = ev.get("details")
    if isinstance(details, list):
        for d in details[:6]:
            ds = str(d).strip()
            if ds:
                lines.append(f"           {ds}")
    url = str(ev.get("html_url") or "").strip()
    if url:
        lines.append(f"           🔗 {url}")
    return "\n".join(lines)


def _cmd_watch(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config, db_override=args.db or "")
    sync = SessionSyncService(cfg)
    host_filter = args.host or ""
    if getattr(args, "mine", False) and not host_filter:
        host_filter = cfg.host_id
    pr_only = not bool(getattr(args, "all_branches", False))
    interval = max(2, int(getattr(args, "interval", 15)))
    limit = max(1, int(getattr(args, "limit", 50)))
    stream_events = not bool(getattr(args, "no_events", False))
    recent_events_count = max(0, int(getattr(args, "recent_events", 5)))
    desktop_notify = bool(getattr(args, "notify", False))

    scope_parts: list[str] = []
    scope_parts.append(f"host={host_filter}" if host_filter else "all hosts")
    if args.repo:
        scope_parts.append(f"repo={args.repo}")
    scope_parts.append("all branches" if not pr_only else "PRs")
    if desktop_notify:
        scope_parts.append("notify=on")
    print(
        f"👀 coding-bot watch ({', '.join(scope_parts)}, interval={interval}s) — Ctrl-C to stop",
        flush=True,
    )

    known: dict[str, tuple[str, int | None, str, str, str]] = {}
    initialized = False
    was_offline = False
    last_event_id = 0

    try:
        while True:
            try:
                items, used_fallback = sync.query_branches(
                    repo_slug=args.repo or "",
                    host_id=host_filter,
                    pr_only=pr_only,
                    limit=limit,
                )
            except TransportError as exc:
                if not was_offline:
                    ts = datetime.now().strftime("%H:%M:%S")
                    print(f"[{ts}] ⚠️ ledger unreachable: {exc}", file=sys.stderr, flush=True)
                    was_offline = True
                if getattr(args, "once", False):
                    return 1
                time.sleep(interval)
                continue

            if was_offline:
                ts = datetime.now().strftime("%H:%M:%S")
                print(f"[{ts}] ✅ reconnected to session ledger", flush=True)
                was_offline = False

            if not initialized:
                if used_fallback:
                    print("⚠️ Central ledger unreachable; watching local backup ledger.", flush=True)
                if not items:
                    print("  (no tracked PRs/branches yet; waiting for updates...)", flush=True)
                else:
                    for it in items:
                        print(_format_watch_row(it), flush=True)
                for it in items:
                    known[_watch_item_key(it)] = _watch_item_sig(it)

                if stream_events and not used_fallback:
                    try:
                        seed_limit = max(1, recent_events_count)
                        seed_events = sync.query_inbox_events(
                            since_id=0,
                            repo_slug=args.repo or "",
                            limit=seed_limit,
                        )
                        if seed_events:
                            last_event_id = max(int(ev.get("id") or 0) for ev in seed_events)
                            if recent_events_count > 0:
                                print(
                                    f"\n--- 近期高信号动态（最近 {len(seed_events)} 条）---",
                                    flush=True,
                                )
                                for ev in seed_events:
                                    print(_format_watch_inbox_event(ev), flush=True)
                    except TransportError:
                        pass

                initialized = True
                if not getattr(args, "once", False):
                    print("\n--- 实时监听中 ---", flush=True)
            else:
                ts = datetime.now().strftime("%H:%M:%S")
                emitted_pr_states: set[tuple[str, int, str]] = set()
                for it in reversed(items):
                    key = _watch_item_key(it)
                    sig = _watch_item_sig(it)
                    prev = known.get(key)
                    if prev != sig:
                        line = _format_watch_delta(it, prev, now_hhmmss=ts)
                        print(line, flush=True)
                        known[key] = sig
                        cur_state = sig[0]
                        prev_state = prev[0] if prev is not None else ""
                        if it.pr_number is not None and cur_state != prev_state and cur_state in (
                            "merged",
                            "closed",
                        ):
                            repo_short = it.repo_slug.rsplit("/", 1)[-1]
                            emitted_pr_states.add((repo_short.lower(), it.pr_number, cur_state))
                            if desktop_notify:
                                host_label = it.latest_session.host_id if it.latest_session else "unknown"
                                status_cn = "PR 已合入" if cur_state == "merged" else "PR 已关闭"
                                send_desktop_notification(
                                    f"coding-bot · {status_cn}",
                                    f"{repo_short} #{it.pr_number} ({host_label}) — {it.branch}",
                                    subtitle=it.pr_title[:60],
                                )

                if stream_events and not used_fallback:
                    try:
                        new_events = sync.query_inbox_events(
                            since_id=last_event_id,
                            repo_slug=args.repo or "",
                            limit=50,
                        )
                    except TransportError:
                        new_events = []
                    for ev in new_events:
                        ev_id = int(ev.get("id") or 0)
                        if ev_id > last_event_id:
                            last_event_id = ev_id
                        ev_type = str(ev.get("event_type") or "")
                        repo_key = str(ev.get("repo_key") or "")
                        repo_slug = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
                        repo_short = repo_slug.rsplit("/", 1)[-1] if repo_slug else ""
                        pr_num = int(ev.get("issue_number") or 0)
                        # Deduplicate PR merge/close if already printed from ledger delta above
                        if ev_type == "pr_merged" and (repo_short.lower(), pr_num, "merged") in emitted_pr_states:
                            continue
                        if ev_type == "pr_closed" and (repo_short.lower(), pr_num, "closed") in emitted_pr_states:
                            continue
                        print(_format_watch_inbox_event(ev, now_hhmmss=ts), flush=True)
                        if desktop_notify and ev_type in _DESKTOP_NOTIFY_EVENT_TYPES:
                            label = FORGE_EVENT_LABELS.get(ev_type, ev_type)
                            sub = f"{repo_short} #{pr_num}" if (repo_short and pr_num > 0) else repo_short
                            body = str(ev.get("summary") or "").splitlines()[0] if ev.get("summary") else label
                            send_desktop_notification(
                                f"coding-bot · {label}",
                                body,
                                subtitle=sub,
                            )

            if getattr(args, "once", False):
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped watching.", flush=True)
        return 0


def _cmd_attach(args: argparse.Namespace) -> int:
    cfg = _resolve_effective_hook_config(args.hook_config, db_override=args.db or "")
    sync = SessionSyncService(cfg)
    try:
        items, used_fallback = sync.query_branches(target=args.target, limit=1)
    except TransportError as exc:
        print(f"Error querying session ledger: {exc}", file=sys.stderr)
        return 1

    if not items:
        print(f"No tracked session found for target: {args.target}", file=sys.stderr)
        return 1
    branch_rec = items[0]
    if not branch_rec.sessions:
        print(f"Tracked entry {branch_rec.display_ref} has no recorded sessions.", file=sys.stderr)
        return 1

    if used_fallback:
        print("⚠️ Central ledger unreachable; using local backup ledger.", file=sys.stderr)

    if args.list_sessions:
        print(f"Sessions for {branch_rec.display_ref} ({branch_rec.branch}):")
        for idx, sess in enumerate(branch_rec.sessions, 1):
            print(
                f"  {idx}. [{sess.host_id}] {sess.client_id} | id={sess.session_id or '-'} "
                f"| 「{sess.session_name}」 | pushes={sess.push_count} | updated={sess.updated_at}"
            )
        return 0

    chosen = branch_rec.sessions[0]
    if args.session_id:
        matches = [
            s
            for s in branch_rec.sessions
            if s.session_id == args.session_id or s.session_id.startswith(args.session_id)
        ]
        if not matches:
            print(f"Session '{args.session_id}' not found on {branch_rec.display_ref}.", file=sys.stderr)
            return 1
        chosen = matches[0]
    elif args.index is not None:
        if args.index < 1 or args.index > len(branch_rec.sessions):
            print(f"--index must be between 1 and {len(branch_rec.sessions)}.", file=sys.stderr)
            return 1
        chosen = branch_rec.sessions[args.index - 1]

    local_host = resolve_local_host_id(cfg)
    if args.local_only:
        local_host = chosen.host_id

    shared_refs: tuple[str, ...] = ()
    if chosen.session_id:
        try:
            all_items, _ = sync.query_branches(host_id=chosen.host_id, limit=100)
            shared_refs = tuple(
                it.display_ref
                for it in all_items
                if any(
                    s.client_id == chosen.client_id and s.session_id == chosen.session_id
                    for s in it.sessions
                )
            )
        except Exception:
            shared_refs = ()

    plan = build_attach_plan(
        branch_record=branch_rec,
        session=chosen,
        local_host_id=local_host,
        shared_branches=shared_refs,
        initial_prompt=args.prompt or "",
        force_worktree=bool(args.worktree),
    )

    for note in plan.notes:
        print(f"[attach] {note}")

    if plan.command is None:
        return 0

    if args.dry_run:
        print(f"[dry-run] cwd={plan.target_cwd}")
        print(f"[dry-run] cmd={' '.join(plan.command)}")
        return 0

    if plan.is_remote:
        proc = subprocess.run(plan.command, check=False)
        return int(proc.returncode)

    proc = subprocess.run(plan.command, cwd=str(plan.target_cwd), check=False)
    return int(proc.returncode)


def configure_install_git_hook_parser(parser: argparse.ArgumentParser) -> None:
    """Attach flags for `coding-bot install git-hook` (and legacy `session install-hook`)."""
    parser.add_argument(
        "--label", default="", help="Machine host_id label (default: short local hostname)"
    )
    parser.add_argument(
        "--bot-host",
        default="",
        help="SSH host running coding-bot (sets --mode ssh automatically when provided)",
    )
    parser.add_argument(
        "--ssh-target",
        default="",
        help="SSH alias for other hosts to reach this machine (default: same as --label)",
    )
    parser.add_argument(
        "--mode",
        default="",
        choices=["", "local", "ssh"],
        help="Sync mode (auto-inferred: 'ssh' when --bot-host is set, else 'local')",
    )
    parser.add_argument("--bot-cli-cmd", default="python3 -m coding_bot", help="Remote CLI command")
    parser.add_argument(
        "--central-db", default="~/.coding-bot/state.db", help="Central state.db path"
    )
    parser.add_argument(
        "--local-db",
        default="~/.coding-bot/local-sessions.db",
        help="Local offline backup DB path",
    )
    parser.add_argument("--default-client", default="", help="Optional default client_id override")
    parser.add_argument("--timeout", type=int, default=5, help="SSH connect timeout seconds")
    parser.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
    parser.add_argument("--hooks-dir", default=str(DEFAULT_HOOKS_DIR))
    parser.add_argument("--no-git-global", action="store_true", help="Do not set git core.hooksPath")
    parser.add_argument("--skip-check", action="store_true", help="Skip SSH connectivity check")
    parser.add_argument(
        "--allow-one-way",
        action="store_true",
        help="Allow install even if reverse SSH check fails",
    )
    parser.add_argument(
        "-i", "--interactive", action="store_true", help="Run interactive setup prompts"
    )
    parser.add_argument(
        "-y", "--yes", action="store_true", help="Accept smart defaults without prompting"
    )
    parser.set_defaults(_session_handler=_cmd_install_hook)


def _configure_list_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
    parser.add_argument("--db", default="")
    parser.add_argument("--repo", default="", help="Filter by repo name or owner/repo")
    parser.add_argument("--host", default="", help="Filter by origin machine host_id")
    parser.add_argument(
        "--mine",
        action="store_true",
        help="Shortcut for --host <current machine host_id from hook.toml>",
    )
    parser.add_argument(
        "--prs",
        "--pr-only",
        dest="prs",
        action="store_true",
        help="Show only entries bound to a Pull Request (hide plain branch pushes)",
    )
    parser.add_argument(
        "--open",
        dest="open_only",
        action="store_true",
        help="Show only open Pull Requests",
    )
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(_session_handler=_cmd_list)


def register_session_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach `coding-bot session <...>`, `coding-bot sessions`, and `coding-bot attach`."""
    p_sess = subparsers.add_parser(
        "session",
        help="Manage PR/branch-to-session tracking hooks, ledger sync, and resume",
    )
    sess_sub = p_sess.add_subparsers(dest="session_command", required=True)

    configure_install_git_hook_parser(
        sess_sub.add_parser(
            "install-hook",
            help="Alias for `coding-bot install git-hook`",
        )
    )

    p_rec = sess_sub.add_parser("record", help="Record a git push event (invoked by pre-push hook)")
    p_rec.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
    p_rec.add_argument("--remote-name", default="origin")
    p_rec.add_argument("--remote-url", default="")
    p_rec.add_argument("--repo-slug", default="")
    p_rec.add_argument("--branch", default="")
    p_rec.add_argument("--sha", default="")
    p_rec.add_argument("--cwd", default="")
    p_rec.set_defaults(_session_handler=_cmd_record)

    p_ing = sess_sub.add_parser("ingest", help="Ingest JSON PushRecord batch on central host")
    p_ing.add_argument("--db", default="~/.coding-bot/state.db")
    p_ing.set_defaults(_session_handler=_cmd_ingest)

    p_ping = sess_sub.add_parser("ping", help="Verify central session ledger reachability")
    p_ping.add_argument("--db", default="~/.coding-bot/state.db")
    p_ping.set_defaults(_session_handler=_cmd_ping)

    p_q = sess_sub.add_parser("query-json", help="Emit tracked branches JSON (internal transport)")
    p_q.add_argument("--db", default="~/.coding-bot/state.db")
    p_q.add_argument("--target", default="")
    p_q.add_argument("--repo", default="")
    p_q.add_argument("--host", default="")
    p_q.add_argument("--prs", dest="prs", action="store_true")
    p_q.add_argument("--open", dest="open_only", action="store_true")
    p_q.add_argument("--limit", type=int, default=30)
    p_q.set_defaults(_session_handler=_cmd_query_json)

    p_iq = sess_sub.add_parser(
        "inbox-json", help="Emit incremental inbox_events JSON (internal transport)"
    )
    p_iq.add_argument("--db", default="~/.coding-bot/state.db")
    p_iq.add_argument("--since-id", type=int, default=0)
    p_iq.add_argument("--repo", default="")
    p_iq.add_argument("--limit", type=int, default=50)
    p_iq.set_defaults(_session_handler=_cmd_inbox_json)

    p_prune = sess_sub.add_parser(
        "prune",
        help="Remove junk records from local-filesystem unit tests or non-branch refs",
    )
    p_prune.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
    p_prune.add_argument("--db", default="")
    p_prune.set_defaults(_session_handler=_cmd_prune)

    p_sync = sess_sub.add_parser("sync", help="Replay unsynced local backup records to central host")
    p_sync.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
    p_sync.add_argument("--limit", type=int, default=100)
    p_sync.set_defaults(_session_handler=_cmd_sync)

    _configure_list_parser(sess_sub.add_parser("list", help="List tracked PR/branch sessions"))
    _configure_list_parser(
        subparsers.add_parser("sessions", help="Shortcut for `coding-bot session list`")
    )

    def _configure_attach(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("target", help="Target PR/branch (e.g. repo#123, #123, URL, or branch)")
        parser.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
        parser.add_argument("--db", default="")
        parser.add_argument("--session-id", default="", help="Pick specific session_id (prefix ok)")
        parser.add_argument("--index", type=int, default=None, help="Pick 1-based session index")
        parser.add_argument("--list", dest="list_sessions", action="store_true", help="List sessions only")
        parser.add_argument("--worktree", action="store_true", help="Always use isolated worktree")
        parser.add_argument("--prompt", default="", help="Optional initial prompt (e.g. CI failure note)")
        parser.add_argument("--dry-run", action="store_true", help="Print resolved command without running")
        parser.add_argument("--local-only", action="store_true", help="Execute locally without SSH hop")
        parser.set_defaults(_session_handler=_cmd_attach)

    _configure_attach(sess_sub.add_parser("attach", help="Resume the session that produced a PR/branch"))
    _configure_attach(subparsers.add_parser("attach", help="Shortcut for `coding-bot session attach`"))

    def _configure_watch(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--hook-config", default=str(DEFAULT_HOOK_CONFIG_PATH))
        parser.add_argument("--db", default="")
        parser.add_argument("--repo", default="", help="Filter by repo name or owner/repo")
        parser.add_argument("--host", default="", help="Filter by origin machine host_id")
        parser.add_argument(
            "--mine",
            action="store_true",
            help="Watch only PRs/branches pushed from the current machine",
        )
        parser.add_argument(
            "--all",
            dest="all_branches",
            action="store_true",
            help="Watch plain branch pushes in addition to bound Pull Requests",
        )
        parser.add_argument(
            "--interval", type=int, default=15, help="Polling interval in seconds (default: 15)"
        )
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument(
            "--recent-events",
            type=int,
            default=5,
            help="Show last N high-signal inbox alerts on startup (default: 5; 0 to hide)",
        )
        parser.add_argument(
            "--no-events",
            action="store_true",
            help="Disable inbox alert streaming (watch PR ledger state transitions only)",
        )
        parser.add_argument(
            "--notify",
            action="store_true",
            help="Send native desktop notifications (macOS Notification Center / Linux notify-send)",
        )
        parser.add_argument(
            "--once", action="store_true", help="Print initial snapshot once and exit"
        )
        parser.set_defaults(_session_handler=_cmd_watch)

    _configure_watch(
        sess_sub.add_parser(
            "watch",
            help="Stream live PR merge/close/push updates in terminal or tmux (zero LLM tokens)",
        )
    )
    _configure_watch(
        subparsers.add_parser(
            "watch",
            help="Shortcut for `coding-bot session watch` (live terminal/tmux PR stream)",
        )
    )


def dispatch_session_command(args: argparse.Namespace) -> int:
    handler = getattr(args, "_session_handler", None)
    if handler is None:
        print("Error: missing session subcommand", file=sys.stderr)
        return 1
    return int(handler(args))
