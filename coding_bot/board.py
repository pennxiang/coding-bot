"""Task board aggregation: combines SQLite task history with live forge Issue/PR/CI blockers."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from coding_bot.config import AppConfig, RepoConfig
from coding_bot.models import CheckStatus, RemoteItemStatus, ReviewSummary, TaskRecord
from coding_bot.providers.base import ForgeProvider, ProviderError
from coding_bot.store import StateStore, utc_now_iso

logger = logging.getLogger("coding_bot.board")

_PR_URL_RE = re.compile(r"/([^/]+/[^/]+)/pulls/(\d+)(?:$|[/?#])")


@dataclass(frozen=True)
class LinkedPRView:
    """One PR created or linked by the bot (primary or cross-repo), enriched with live status."""

    repo_slug: str
    number: int
    url: str
    branch: str = ""
    remote: RemoteItemStatus | None = None
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class BoardItem:
    """Aggregated view of one Issue or PR touched by coding-bot."""

    repo_key: str
    repo_slug: str
    repo_short: str
    issue_number: int
    title: str
    html_url: str
    is_pr: bool
    bucket: str  # active | blocked | done | failed
    remote_state: str  # open | merged | closed | unknown
    latest_job_id: str
    latest_mode: str
    latest_status: str
    latest_backend: str
    latest_model: str
    latest_error: str
    latest_event: str
    latest_patch_path: str
    latest_session_id: str
    updated_at: str
    run_count: int
    total_tokens: int
    branch: str = ""
    remote: RemoteItemStatus | None = None
    linked_prs: tuple[LinkedPRView, ...] = ()
    blockers: tuple[str, ...] = ()
    recent_jobs: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class BoardSnapshot:
    """Point-in-time task board snapshot for Web UI, CLI, and WeChat."""

    generated_at: str
    bot_name: str
    days: int
    daily_usage: dict[str, int]
    counts: dict[str, int]
    items: tuple[BoardItem, ...] = field(default_factory=tuple)


def parse_pr_urls_json(raw: str | None) -> list[dict[str, Any]]:
    """Decode stored JSON list of linked PR records safely."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            out: list[dict[str, Any]] = []
            for item in data:
                if isinstance(item, dict) and item.get("url"):
                    out.append(item)
            return out
    except json.JSONDecodeError:
        pass
    return []


def compute_remote_blockers(remote: RemoteItemStatus | None) -> list[str]:
    """Derive human-readable blocker messages from a live RemoteItemStatus."""
    if remote is None:
        return []
    if remote.error:
        return [f"远端查询失败：{remote.error[:100]}"]
    if remote.state in ("merged", "closed"):
        return []

    blockers: list[str] = []
    if remote.is_pr:
        if remote.draft:
            blockers.append("草稿 PR（待标为 Ready）")
        if remote.mergeable is False:
            blockers.append("存在合并冲突（需 rebase/解决冲突）")

        failed_checks: list[str] = []
        pending_checks: list[str] = []
        for chk in remote.checks:
            st = chk.state.lower()
            if st in ("failure", "error", "timed_out", "action_required"):
                label = f"{chk.context}" + (f" ({chk.description[:40]})" if chk.description else "")
                failed_checks.append(label)
            elif st in ("pending", "queued", "in_progress"):
                pending_checks.append(chk.context)
        if failed_checks:
            blockers.append("门禁失败：" + "、".join(failed_checks[:4]))
        if pending_checks:
            blockers.append("CI 运行中：" + "、".join(pending_checks[:4]))

        req_changes = [r.reviewer for r in remote.reviews if r.state == "REQUEST_CHANGES"]
        approvals = [r.reviewer for r in remote.reviews if r.state == "APPROVED"]
        if req_changes:
            blockers.append("Review 要求修改：" + "、".join(req_changes))
        elif not failed_checks and not pending_checks and not approvals:
            blockers.append("等待 Review Approve / 合入")
        elif not failed_checks and not pending_checks and approvals:
            blockers.append(f"已 Approve（{', '.join(approvals)}），待合入")
    else:
        blockers.append("Issue 仍处于 Open")

    return blockers


class BoardService:
    """Aggregates local SQLite task records with cached live forge status & CI blockers."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: StateStore,
        providers: dict[str, ForgeProvider],
        cache_ttl_sec: float = 30.0,
    ) -> None:
        self.config = config
        self.store = store
        self.providers = providers
        self.cache_ttl_sec = cache_ttl_sec
        self._repos_by_key: dict[str, RepoConfig] = {r.repo_key: r for r in config.repos}
        self._repos_by_slug: dict[str, RepoConfig] = {r.slug.lower(): r for r in config.repos}
        self._cache_lock = threading.Lock()
        self._remote_cache: dict[tuple[str, str, int], tuple[float, RemoteItemStatus]] = {}

    def _provider_for_slug(self, repo_slug: str, fallback_provider: str = "") -> tuple[str, ForgeProvider | None]:
        rcfg = self._repos_by_slug.get(repo_slug.lower())
        if rcfg is not None:
            return rcfg.provider, self.providers.get(rcfg.provider)
        if fallback_provider and fallback_provider in self.providers:
            return fallback_provider, self.providers[fallback_provider]
        return "", None

    def _fetch_remote_cached(
        self,
        provider_name: str,
        repo_slug: str,
        number: int,
        *,
        force_refresh: bool = False,
    ) -> RemoteItemStatus | None:
        provider = self.providers.get(provider_name)
        if provider is None or number <= 0:
            return None
        key = (provider_name, repo_slug.lower(), number)
        now = time.monotonic()
        if not force_refresh:
            with self._cache_lock:
                cached = self._remote_cache.get(key)
                if cached is not None and (now - cached[0]) < self.cache_ttl_sec:
                    return cached[1]
        try:
            status = provider.get_remote_item_status(repo_slug, number)
        except Exception as exc:
            logger.debug("Board remote status fetch failed for %s #%d: %s", repo_slug, number, exc)
            status = RemoteItemStatus(
                repo_slug=repo_slug,
                number=number,
                is_pr=False,
                state="unknown",
                error=str(exc)[:180],
            )
        with self._cache_lock:
            self._remote_cache[key] = (time.monotonic(), status)
        return status

    def get_snapshot(
        self,
        *,
        days: int = 14,
        limit: int = 120,
        force_refresh: bool = False,
        fetch_remote: bool = True,
    ) -> BoardSnapshot:
        """Build a live BoardSnapshot grouped by (repo_key, issue_number)."""
        since_iso: str | None = None
        if days > 0:
            since_dt = datetime.now(timezone.utc) - timedelta(days=days)
            since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        tasks = self.store.list_recent_tasks_all(
            limit=limit, since_iso=since_iso, include_weixin_chat=False
        )
        daily = self.store.get_daily_usage()

        grouped: dict[tuple[str, int], list[TaskRecord]] = {}
        order: list[tuple[str, int]] = []
        for t in tasks:
            if t.issue_number <= 0:
                continue
            key = (t.repo_key, t.issue_number)
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(t)

        # Collect all remote targets (primary items + linked PRs) to fetch concurrently.
        remote_targets: dict[tuple[str, str, int], tuple[str, str, int]] = {}
        linked_raw_by_group: dict[tuple[str, int], list[dict[str, Any]]] = {}

        for key in order:
            repo_key, issue_num = key
            repo_tasks = grouped[key]
            rcfg = self._repos_by_key.get(repo_key)
            if rcfg is not None:
                prov_name, repo_slug = rcfg.provider, rcfg.slug
            elif ":" in repo_key:
                prov_name, repo_slug = repo_key.split(":", 1)
            else:
                prov_name, repo_slug = "", repo_key

            if prov_name in self.providers:
                remote_targets[(prov_name, repo_slug.lower(), issue_num)] = (
                    prov_name,
                    repo_slug,
                    issue_num,
                )

            seen_pr_urls: set[str] = set()
            pr_entries: list[dict[str, Any]] = []
            for t in repo_tasks:
                for entry in parse_pr_urls_json(t.pr_urls):
                    u = str(entry.get("url") or "").strip()
                    if not u or u in seen_pr_urls:
                        continue
                    seen_pr_urls.add(u)
                    p_slug = str(entry.get("repo") or "").strip()
                    p_num = int(entry.get("number") or 0)
                    if not p_slug or not p_num:
                        m = _PR_URL_RE.search(u)
                        if m:
                            p_slug = p_slug or m.group(1)
                            p_num = p_num or int(m.group(2))
                    norm_entry = {
                        "repo": p_slug or repo_slug,
                        "number": p_num,
                        "url": u,
                        "branch": str(entry.get("branch") or ""),
                    }
                    pr_entries.append(norm_entry)
                    if p_num > 0 and norm_entry["repo"]:
                        lp_prov, _ = self._provider_for_slug(
                            norm_entry["repo"], fallback_provider=prov_name
                        )
                        if lp_prov:
                            remote_targets[(lp_prov, norm_entry["repo"].lower(), p_num)] = (
                                lp_prov,
                                norm_entry["repo"],
                                p_num,
                            )
            linked_raw_by_group[key] = pr_entries

        remote_results: dict[tuple[str, str, int], RemoteItemStatus | None] = {}
        if fetch_remote and remote_targets:
            with ThreadPoolExecutor(max_workers=min(6, len(remote_targets))) as pool:
                futs = {
                    pool.submit(
                        self._fetch_remote_cached,
                        pname,
                        slug,
                        num,
                        force_refresh=force_refresh,
                    ): k
                    for k, (pname, slug, num) in remote_targets.items()
                }
                for fut in as_completed(futs):
                    k = futs[fut]
                    try:
                        remote_results[k] = fut.result()
                    except Exception:
                        remote_results[k] = None

        items: list[BoardItem] = []
        counts = {"active": 0, "blocked": 0, "done": 0, "failed": 0}

        for key in order:
            repo_key, issue_num = key
            repo_tasks = grouped[key]  # newest first
            latest = repo_tasks[0]
            rcfg = self._repos_by_key.get(repo_key)
            if rcfg is not None:
                prov_name, repo_slug = rcfg.provider, rcfg.slug
            elif ":" in repo_key:
                prov_name, repo_slug = repo_key.split(":", 1)
            else:
                prov_name, repo_slug = "", repo_key
            repo_short = repo_slug.rsplit("/", 1)[-1]

            remote = remote_results.get((prov_name, repo_slug.lower(), issue_num))
            title = (
                (remote.title if remote and remote.title else "")
                or next((t.issue_title for t in repo_tasks if t.issue_title), "")
                or f"#{issue_num}"
            )
            html_url = (
                (remote.html_url if remote and remote.html_url else "")
                or next((t.issue_url for t in repo_tasks if t.issue_url), "")
                or ""
            )
            is_pr = bool(remote.is_pr) if remote is not None else ("/pulls/" in html_url)
            remote_state = remote.state if remote is not None else "unknown"
            branch = (
                next((t.branch for t in repo_tasks if t.branch), "")
                or (remote.head_branch if remote and remote.head_branch else "")
            )

            linked_views: list[LinkedPRView] = []
            for entry in linked_raw_by_group.get(key, []):
                lp_slug = entry["repo"]
                lp_num = int(entry["number"] or 0)
                lp_prov, _ = self._provider_for_slug(lp_slug, fallback_provider=prov_name)
                lp_remote = (
                    remote_results.get((lp_prov, lp_slug.lower(), lp_num))
                    if lp_prov and lp_num > 0
                    else None
                )
                lp_blockers = tuple(compute_remote_blockers(lp_remote))
                linked_views.append(
                    LinkedPRView(
                        repo_slug=lp_slug,
                        number=lp_num,
                        url=entry["url"],
                        branch=entry.get("branch") or (lp_remote.head_branch if lp_remote else ""),
                        remote=lp_remote,
                        blockers=lp_blockers,
                    )
                )

            has_active = any(t.status in ("queued", "running") for t in repo_tasks)
            blockers: list[str] = []
            if has_active:
                bucket = "active"
                active_task = next(t for t in repo_tasks if t.status in ("queued", "running"))
                ev = active_task.last_event or (
                    "排队等待槽位" if active_task.status == "queued" else "执行中..."
                )
                blockers.append(f"{active_task.status}: {ev}")
            elif latest.status in ("failed", "cancelled"):
                bucket = "failed"
                if latest.error:
                    blockers.append(latest.error.splitlines()[0][:160])
                if latest.patch_path:
                    blockers.append(f"补丁已备份：{latest.patch_path}")
            else:
                # Latest bot task succeeded; evaluate remote lifecycle & linked PRs.
                primary_closed = remote_state in ("merged", "closed")
                open_linked = [
                    lp for lp in linked_views if lp.remote is None or lp.remote.state == "open"
                ]
                if primary_closed and not open_linked:
                    bucket = "done"
                elif not primary_closed and remote_state == "open":
                    bucket = "blocked"
                    if is_pr:
                        blockers.extend(compute_remote_blockers(remote))
                    elif linked_views:
                        for lp in linked_views:
                            lp_state = lp.remote.state if lp.remote else "unknown"
                            if lp_state == "merged":
                                continue
                            short_lp = lp.repo_slug.rsplit("/", 1)[-1]
                            if lp.blockers:
                                blockers.append(
                                    f"PR {short_lp}#{lp.number}: " + "；".join(lp.blockers)
                                )
                            else:
                                blockers.append(f"PR {short_lp}#{lp.number} [{lp_state}]")
                        if not blockers:
                            blockers.append("关联 PR 已合入，原 Issue 尚未关闭")
                    else:
                        blockers.append("Issue 仍处于 Open（暂无关联 PR）")
                elif open_linked:
                    bucket = "blocked"
                    for lp in open_linked:
                        short_lp = lp.repo_slug.rsplit("/", 1)[-1]
                        if lp.blockers:
                            blockers.append(f"PR {short_lp}#{lp.number}: " + "；".join(lp.blockers))
                        else:
                            blockers.append(f"PR {short_lp}#{lp.number} [open]")
                else:
                    bucket = "done"

            counts[bucket] += 1
            total_tokens = sum(t.total_tokens for t in repo_tasks)
            recent_jobs = tuple(
                {
                    "job_id": t.job_id,
                    "mode": t.mode,
                    "status": t.status,
                    "backend": t.backend,
                    "model_id": t.model_id,
                    "total_tokens": t.total_tokens,
                    "created_at": t.created_at,
                    "updated_at": t.updated_at,
                    "session_id": t.session_id or "",
                    "error": (t.error or "")[:200],
                }
                for t in repo_tasks[:8]
            )
            items.append(
                BoardItem(
                    repo_key=repo_key,
                    repo_slug=repo_slug,
                    repo_short=repo_short,
                    issue_number=issue_num,
                    title=title,
                    html_url=html_url,
                    is_pr=is_pr,
                    bucket=bucket,
                    remote_state=remote_state,
                    latest_job_id=latest.job_id,
                    latest_mode=latest.mode,
                    latest_status=latest.status,
                    latest_backend=latest.backend,
                    latest_model=latest.model_id,
                    latest_error=(latest.error or "")[:240],
                    latest_event=latest.last_event or "",
                    latest_patch_path=latest.patch_path or "",
                    latest_session_id=latest.session_id or "",
                    updated_at=latest.updated_at,
                    run_count=len(repo_tasks),
                    total_tokens=total_tokens,
                    branch=branch,
                    remote=remote,
                    linked_prs=tuple(linked_views),
                    blockers=tuple(blockers),
                    recent_jobs=recent_jobs,
                )
            )

        # Order items: active -> blocked -> failed -> done (newest updated within each bucket).
        bucket_rank = {"active": 0, "blocked": 1, "failed": 2, "done": 3}
        items.sort(key=lambda it: (bucket_rank.get(it.bucket, 9), it.updated_at), reverse=False)
        # Keep newest-first inside each bucket.
        ordered_items: list[BoardItem] = []
        for b in ("active", "blocked", "failed", "done"):
            group = [it for it in items if it.bucket == b]
            group.sort(key=lambda it: it.updated_at, reverse=True)
            ordered_items.extend(group)

        return BoardSnapshot(
            generated_at=utc_now_iso(),
            bot_name=self.config.general.bot_name,
            days=days,
            daily_usage=daily,
            counts=counts,
            items=tuple(ordered_items),
        )


def _remote_to_dict(remote: RemoteItemStatus | None) -> dict[str, Any] | None:
    if remote is None:
        return None
    return {
        "repo_slug": remote.repo_slug,
        "number": remote.number,
        "is_pr": remote.is_pr,
        "state": remote.state,
        "title": remote.title,
        "html_url": remote.html_url,
        "head_sha": remote.head_sha,
        "head_branch": remote.head_branch,
        "mergeable": remote.mergeable,
        "draft": remote.draft,
        "error": remote.error,
        "checks": [
            {
                "context": c.context,
                "state": c.state,
                "description": c.description,
                "target_url": c.target_url,
            }
            for c in remote.checks
        ],
        "reviews": [{"reviewer": r.reviewer, "state": r.state} for r in remote.reviews],
    }


def snapshot_to_dict(snap: BoardSnapshot) -> dict[str, Any]:
    """Serialize a BoardSnapshot into JSON-ready dictionaries for `/api/board`."""
    return {
        "generated_at": snap.generated_at,
        "bot_name": snap.bot_name,
        "days": snap.days,
        "daily_usage": snap.daily_usage,
        "counts": snap.counts,
        "items": [
            {
                "repo_key": it.repo_key,
                "repo_slug": it.repo_slug,
                "repo_short": it.repo_short,
                "issue_number": it.issue_number,
                "title": it.title,
                "html_url": it.html_url,
                "is_pr": it.is_pr,
                "bucket": it.bucket,
                "remote_state": it.remote_state,
                "latest_job_id": it.latest_job_id,
                "latest_mode": it.latest_mode,
                "latest_status": it.latest_status,
                "latest_backend": it.latest_backend,
                "latest_model": it.latest_model,
                "latest_error": it.latest_error,
                "latest_event": it.latest_event,
                "latest_patch_path": it.latest_patch_path,
                "latest_session_id": it.latest_session_id,
                "updated_at": it.updated_at,
                "run_count": it.run_count,
                "total_tokens": it.total_tokens,
                "branch": it.branch,
                "blockers": list(it.blockers),
                "remote": _remote_to_dict(it.remote),
                "linked_prs": [
                    {
                        "repo_slug": lp.repo_slug,
                        "number": lp.number,
                        "url": lp.url,
                        "branch": lp.branch,
                        "blockers": list(lp.blockers),
                        "remote": _remote_to_dict(lp.remote),
                    }
                    for lp in it.linked_prs
                ],
                "recent_jobs": list(it.recent_jobs),
            }
            for it in snap.items
        ],
    }


def format_board_text(snap: BoardSnapshot, *, max_per_bucket: int = 8) -> str:
    """Render a compact, mobile-friendly task board for WeChat DM and terminal CLI."""
    window_label = f"近 {snap.days} 天" if snap.days > 0 else "全部历史"
    lines = [
        f"📋 {snap.bot_name} 任务看板（{window_label}）",
        f"今日：{snap.daily_usage['jobs']} 任务 | {snap.daily_usage['total_tokens']:,} tokens",
        (
            f"汇总：🔥进行中 {snap.counts['active']} · "
            f"🟡待合入/卡点 {snap.counts['blocked']} · "
            f"❌失败 {snap.counts['failed']} · "
            f"✅已完结 {snap.counts['done']}"
        ),
    ]
    if not snap.items:
        lines.append("\n暂无任务记录。")
        return "\n".join(lines)

    sections = [
        ("active", "🔥 进行中 / 排队"),
        ("blocked", "🟡 待合入 / 卡点"),
        ("failed", "❌ 执行失败"),
        ("done", "✅ 已合入 / 已关闭"),
    ]
    for bucket, heading in sections:
        group = [it for it in snap.items if it.bucket == bucket]
        if not group:
            continue
        lines.append(f"\n【{heading} ({len(group)})】")
        for it in group[:max_per_bucket]:
            kind = "PR" if it.is_pr else "Issue"
            state_tag = f"[{kind}:{it.remote_state}]" if it.remote_state != "unknown" else ""
            short_title = it.title[:48] + ("…" if len(it.title) > 48 else "")
            lines.append(
                f"• {it.repo_short} #{it.issue_number} {state_tag} ({it.latest_mode}) {short_title}"
            )
            if it.linked_prs:
                pr_parts = []
                for lp in it.linked_prs:
                    st = lp.remote.state if lp.remote else "?"
                    pr_parts.append(f"{lp.repo_slug.rsplit('/', 1)[-1]}#{lp.number}[{st}]")
                lines.append("  ↳ 关联 PR：" + ", ".join(pr_parts))
            if it.blockers:
                lines.append("  ↳ 卡点：" + " | ".join(it.blockers[:2]))
        if len(group) > max_per_bucket:
            lines.append(f"  … 其余 {len(group) - max_per_bucket} 项请运行 coding-bot board 查看")

    return "\n".join(lines)
