"""High-signal Gitea/GitHub inbox watcher (comments, @mentions, PR reviews, CI results)."""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

from coding_bot.config import AppConfig, InboxConfig, ProviderConfig, RepoConfig
from coding_bot.models import (
    CheckStatus,
    Comment,
    ForgeEvent,
    IssueOrPR,
    PullReview,
    ReviewInlineComment,
)
from coding_bot.notifier import FORGE_EVENT_LABELS, Notifier, format_forge_event_text
from coding_bot.parser import is_bot_reply
from coding_bot.providers.base import ForgeProvider, ProviderError
from coding_bot.sessions.ledger import SessionLedger
from coding_bot.store import StateStore, utc_now_iso

logger = logging.getLogger("coding_bot.inbox")

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")

_CI_FAIL_RE = re.compile(
    r"(?:\b(?:failed|failure|error|errored|unstable|aborted|timed[_\s-]?out)\b"
    r"|失败|未通过|异常|报错|❌)",
    re.IGNORECASE,
)
_CI_PASS_RE = re.compile(
    r"(?:\b(?:success|succeeded|passed|all checks passed|build ok)\b"
    r"|构建成功|测试通过|执行成功|全部通过|成功|通过|✅)",
    re.IGNORECASE,
)
_CI_PENDING_RE = re.compile(
    r"(?:\b(?:started|queued|building|running|pending|in[_\s-]?progress|triggered)\b"
    r"|开始构建|构建中|进行中|已触发|排队中|运行中)",
    re.IGNORECASE,
)

_FAILED_STATES = frozenset({"failure", "error", "timed_out", "action_required"})
_PENDING_STATES = frozenset({"pending", "queued", "in_progress"})
_PASSED_STATES = frozenset({"success", "neutral", "skipped"})
_IGNORED_CHECK_STATES = frozenset({"cancelled", "stale"})

_EVENT_LABELS = FORGE_EVENT_LABELS


@dataclass(frozen=True)
class ExtractedCommentSignal:
    """Structured result returned by a CommentExtractor plugin.

    ``action`` must be one of:
    - ``"drop"``: silence the comment as noise (deduped in store, never notified).
    - ``"emit"``: emit a ForgeEvent using the extracted fields.
    - ``"passthrough"``: defer to lower-priority extractors or generic rules.
    """

    action: str
    event_type: str = ""
    summary: str = ""
    details: tuple[str, ...] = ()
    html_url: str = ""
    action_hint: str = ""


class CommentExtractor(ABC):
    """Pluggable deterministic comment filter/parser for CI and review bots."""

    name: str = ""
    priority: int = 100

    @abstractmethod
    def extract(
        self,
        comment: Comment,
        repo_cfg: RepoConfig,
        item: IssueOrPR | None,
    ) -> ExtractedCommentSignal | None:
        """Return an ExtractedCommentSignal or None to fall through."""


_COMMENT_EXTRACTORS: list[CommentExtractor] = []
_COMMENT_EXTRACTORS_LOCK = threading.Lock()


def register_comment_extractor(extractor: CommentExtractor) -> None:
    """Register (or replace by name) a CommentExtractor ordered by ascending priority."""
    name = (extractor.name or extractor.__class__.__name__).strip()
    with _COMMENT_EXTRACTORS_LOCK:
        _COMMENT_EXTRACTORS[:] = [
            e for e in _COMMENT_EXTRACTORS if (e.name or e.__class__.__name__).strip() != name
        ]
        _COMMENT_EXTRACTORS.append(extractor)
        _COMMENT_EXTRACTORS.sort(
            key=lambda e: (int(getattr(e, "priority", 100)), (e.name or e.__class__.__name__))
        )


def unregister_comment_extractor(name: str) -> None:
    """Remove a registered CommentExtractor by name (no-op if absent)."""
    target = name.strip()
    with _COMMENT_EXTRACTORS_LOCK:
        _COMMENT_EXTRACTORS[:] = [
            e for e in _COMMENT_EXTRACTORS if (e.name or e.__class__.__name__).strip() != target
        ]


def registered_comment_extractors() -> tuple[CommentExtractor, ...]:
    """Return a snapshot tuple of currently registered CommentExtractors."""
    with _COMMENT_EXTRACTORS_LOCK:
        return tuple(_COMMENT_EXTRACTORS)


def _resolve_digest_tz(tz_name: str) -> tuple[tzinfo, str]:
    """Resolve an IANA timezone name or fall back to the host local timezone."""
    cleaned = (tz_name or "").strip()
    if cleaned:
        return ZoneInfo(cleaned), cleaned
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    return local_tz, getattr(local_tz, "key", None) or local_tz.tzname(None) or "local"


def _parse_iso_utc(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _clean_snippet(text: str, max_len: int = 240) -> str:
    """Clean markdown/HTML clutter into a readable single-paragraph or compact snippet."""
    cleaned = _HTML_COMMENT_RE.sub("", text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return ""
    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    non_quote = [ln for ln in raw_lines if not ln.startswith(">")]
    chosen = non_quote if non_quote else raw_lines
    joined = "\n".join(chosen)
    joined = _MULTI_SPACE_RE.sub(" ", joined)
    joined = _MULTI_NEWLINE_RE.sub("\n", joined).strip()
    if len(joined) > max_len:
        return joined[: max_len - 1].rstrip() + "…"
    return joined


def _classify_ci_comment(body: str) -> str:
    """Classify a CI bot comment into 'failed', 'passed', 'pending', or 'other'."""
    cleaned = _HTML_COMMENT_RE.sub("", body or "").strip()
    if not cleaned:
        return "other"
    if _CI_FAIL_RE.search(cleaned):
        return "failed"
    if _CI_PASS_RE.search(cleaned):
        return "passed"
    if _CI_PENDING_RE.search(cleaned):
        return "pending"
    return "other"


def format_inbox_history_text(rows: list[dict[str, Any]], *, bot_name: str = "Coding Bot") -> str:
    """Render recent persisted high-signal inbox alerts for WeChat DM and CLI."""
    if not rows:
        return f"📭 {bot_name} 精选消息\n暂无近期高优先级动态（评论 / Review / CI）。"
    lines = [f"📬 {bot_name} 近期精选消息（共 {len(rows)} 条）"]
    for row in rows:
        label = _EVENT_LABELS.get(str(row.get("event_type") or ""), "🔔")
        repo_key = str(row.get("repo_key") or "")
        repo_slug = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
        repo_short = repo_slug.rsplit("/", 1)[-1]
        num = int(row.get("issue_number") or 0)
        author = str(row.get("author") or "").strip()
        summary = str(row.get("summary") or "").strip().splitlines()[0] if row.get("summary") else ""
        summary_s = summary[:90] + ("…" if len(summary) > 90 else "")
        ts = str(row.get("created_at") or "")
        ts_short = ts[5:16].replace("T", " ") if len(ts) >= 16 else ts
        who = f" @{author}" if author else ""
        lines.append(f"\n• {label} {repo_short} #{num}{who} ({ts_short})")
        if summary_s:
            lines.append(f"  {summary_s}")
        url = str(row.get("html_url") or "").strip()
        if url:
            lines.append(f"  {url}")
    return "\n".join(lines)


class InboxWatcher:
    """Filters and aggregates high-signal forge events (comments, PR reviews, CI results)."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: StateStore,
        providers: dict[str, ForgeProvider],
        notifier: Notifier,
        session_ledger: SessionLedger | None = None,
        comment_extractors: Sequence[CommentExtractor] | None = None,
        item_cache_ttl_sec: float = 300.0,
        bot_touched_days: int = 30,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.inbox_cfg: InboxConfig = config.inbox or InboxConfig(enabled=False)
        self.store = store
        self.providers = providers
        self.notifier = notifier
        self.session_ledger = session_ledger
        self._comment_extractors = (
            tuple(comment_extractors) if comment_extractors is not None else None
        )
        self.item_cache_ttl_sec = item_cache_ttl_sec
        self.bot_touched_days = bot_touched_days
        self._clock = clock

        self._lock = threading.Lock()
        self._item_cache: dict[tuple[str, int], tuple[float, IssueOrPR]] = {}
        self._ignore_authors_lower = frozenset(a.lower() for a in self.inbox_cfg.ignore_authors)
        self._ci_author_patterns = tuple(p.lower() for p in self.inbox_cfg.ci_authors)
        self._ignore_body_res = tuple(
            re.compile(pat, re.IGNORECASE | re.MULTILINE)
            for pat in self.inbox_cfg.ignore_body_patterns
        )

    def _watch_users_for(self, provider_cfg: ProviderConfig) -> frozenset[str]:
        raw = self.inbox_cfg.watch_users or provider_cfg.allowed_users
        return frozenset(u.strip().lower() for u in raw if u.strip())

    def _is_ci_author(self, author: str) -> bool:
        low = author.strip().lower()
        if not low:
            return False
        for pat in self._ci_author_patterns:
            if low == pat or fnmatch.fnmatch(low, pat):
                return True
        return False

    def _is_ignored_body(self, body: str) -> bool:
        text = (body or "").strip()
        if not text:
            return True
        return any(rx.search(text) for rx in self._ignore_body_res)

    @staticmethod
    def _mentions_any(body: str, watch_users: frozenset[str]) -> bool:
        if not body or not watch_users:
            return False
        for user in watch_users:
            pattern = rf"(?<![A-Za-z0-9_-])@{re.escape(user)}(?![A-Za-z0-9_-])"
            if re.search(pattern, body, re.IGNORECASE):
                return True
        return False

    def _touched_issues(self, repo_key: str) -> set[int]:
        if not self.inbox_cfg.include_bot_touched:
            return set()
        since_iso: str | None = None
        if self.bot_touched_days > 0:
            since_dt = datetime.now(timezone.utc) - timedelta(days=self.bot_touched_days)
            since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.store.list_touched_issue_numbers(repo_key, since_iso=since_iso)

    def _is_item_relevant(
        self,
        repo_key: str,
        item: IssueOrPR,
        watch_users: frozenset[str],
        touched: set[int] | None = None,
    ) -> bool:
        if item.author.strip().lower() in watch_users:
            return True
        if any(u.strip().lower() in watch_users for u in item.assignees):
            return True
        if any(u.strip().lower() in watch_users for u in item.requested_reviewers):
            return True
        if self.inbox_cfg.include_bot_touched:
            touched_set = touched if touched is not None else self._touched_issues(repo_key)
            if item.number in touched_set:
                return True
        return False

    def _is_ci_relevant(
        self,
        repo_key: str,
        item: IssueOrPR,
        watch_users: frozenset[str],
        touched: set[int] | None = None,
    ) -> bool:
        """CI results are relevant on PRs I authored, am assigned to, or bot touched (not mere review requests)."""
        if item.author.strip().lower() in watch_users:
            return True
        if any(u.strip().lower() in watch_users for u in item.assignees):
            return True
        if self.inbox_cfg.include_bot_touched:
            touched_set = touched if touched is not None else self._touched_issues(repo_key)
            if item.number in touched_set:
                return True
        return False

    def _cache_item(self, repo_key: str, item: IssueOrPR) -> None:
        with self._lock:
            self._item_cache[(repo_key, item.number)] = (self._clock(), item)

    def _get_item_cached(
        self, repo_cfg: RepoConfig, provider: ForgeProvider, issue_number: int
    ) -> IssueOrPR | None:
        key = (repo_cfg.repo_key, issue_number)
        now = self._clock()
        with self._lock:
            cached = self._item_cache.get(key)
            if cached is not None and (now - cached[0]) < self.item_cache_ttl_sec:
                return cached[1]
        try:
            item = provider.get_issue_or_pr(repo_cfg.slug, issue_number)
        except Exception as exc:
            logger.debug(
                "Inbox failed to fetch metadata for %s #%d: %s", repo_cfg.slug, issue_number, exc
            )
            return None
        self._cache_item(repo_cfg.repo_key, item)
        return item

    def _enrich_with_session_hint(self, event: ForgeEvent) -> ForgeEvent:
        """Attach origin host/client/session_name and `attach` hint when tracked in ledger."""
        if (
            self.session_ledger is None
            or event.issue_number <= 0
            or event.event_type
            not in ("ci_failed", "approval_blocked", "review_changes", "review_comment", "mention")
        ):
            return event
        try:
            tracked = self.session_ledger.get_by_repo_pr(event.repo_slug, event.issue_number)
        except Exception:
            return event
        if tracked is None or tracked.latest_session is None:
            return event
        sess = tracked.latest_session
        sid_part = f" ({sess.session_id[:10]})" if sess.session_id else ""
        name_part = f" · 「{sess.session_name[:36]}」" if sess.session_name else ""
        extra = (
            f"来源会话：{sess.host_id} · {sess.client_id}{name_part}{sid_part}",
            f"恢复现场：coding-bot attach {tracked.display_ref}",
        )
        return replace(event, details=(*event.details, *extra))

    def _emit_event(self, event: ForgeEvent, *, notify: bool = True) -> bool:
        """Persist dedupe record and push via unified Notifier if newly recorded and `notify=True`."""
        final_event = self._enrich_with_session_hint(event) if notify else event
        inserted = self.store.record_inbox_event(final_event, notified=notify)
        if not inserted:
            return False
        if notify:
            try:
                self.notifier.on_forge_event(final_event)
            except Exception as exc:
                logger.warning("Inbox notifier failed for %s: %s", final_event.dedupe_key, exc)
        return True

    def handle_comment(
        self,
        repo_cfg: RepoConfig,
        provider_cfg: ProviderConfig,
        provider: ForgeProvider,
        comment: Comment,
    ) -> ForgeEvent | None:
        """Evaluate one non-trigger comment and push an alert if high-signal and relevant."""
        if not self.inbox_cfg.enabled:
            return None
        if is_bot_reply(comment.body, self.config.general.reply_marker):
            return None

        watch_users = self._watch_users_for(provider_cfg)
        author_low = comment.author.strip().lower()
        if not author_low or author_low in watch_users:
            return None
        if author_low in self._ignore_authors_lower:
            return None
        if self._is_ignored_body(comment.body):
            return None

        dedupe_key = f"comment:{repo_cfg.repo_key}:{comment.id}"
        if self.store.is_inbox_seen(dedupe_key):
            return None

        mentioned = self._mentions_any(comment.body, watch_users)
        item = self._get_item_cached(repo_cfg, provider, comment.issue_number)
        relevant_item = (
            self._is_item_relevant(repo_cfg.repo_key, item, watch_users)
            if item is not None
            else False
        )
        ci_relevant = (
            self._is_ci_relevant(repo_cfg.repo_key, item, watch_users)
            if item is not None
            else False
        )

        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        item_title = item.title if item is not None else ""
        is_pr = item.is_pr if item is not None else comment.is_pr_hint
        html_url = comment.html_url or (item.html_url if item is not None else "")

        # 0. Pluggable deterministic comment extractors (zero-token custom parsers)
        extractors = (
            self._comment_extractors
            if self._comment_extractors is not None
            else registered_comment_extractors()
        )
        for extractor in extractors:
            try:
                signal = extractor.extract(comment, repo_cfg, item)
            except Exception as exc:
                logger.warning(
                    "CommentExtractor '%s' failed on %s #%d comment %s: %s",
                    extractor.name or extractor.__class__.__name__,
                    repo_cfg.slug,
                    comment.issue_number,
                    comment.id,
                    exc,
                )
                continue
            if signal is None or signal.action == "passthrough":
                continue
            if signal.action == "drop":
                self._emit_event(
                    ForgeEvent(
                        event_type="comment",
                        repo_key=repo_cfg.repo_key,
                        repo_slug=repo_cfg.slug,
                        issue_number=comment.issue_number,
                        is_pr=is_pr,
                        item_title=item_title,
                        author=comment.author,
                        summary="",
                        html_url=html_url,
                        dedupe_key=dedupe_key,
                        created_at=comment.created_at or utc_now_iso(),
                    ),
                    notify=False,
                )
                return None
            if signal.action == "emit":
                ev_type = signal.event_type or "comment"
                if ev_type == "ci_failed":
                    if not (ci_relevant or mentioned) or not self.inbox_cfg.notify_ci_failure:
                        return None
                elif ev_type == "ci_passed":
                    if not (ci_relevant or mentioned) or not self.inbox_cfg.notify_ci_success:
                        return None
                elif ev_type == "approval_blocked":
                    if not (ci_relevant or relevant_item or mentioned):
                        return None
                elif ev_type in ("review_changes", "review_comment", "review_approved"):
                    if not (relevant_item or mentioned) or not self.inbox_cfg.notify_reviews:
                        return None
                elif not (relevant_item or ci_relevant or mentioned):
                    return None
                ev = ForgeEvent(
                    event_type=ev_type,
                    repo_key=repo_cfg.repo_key,
                    repo_slug=repo_cfg.slug,
                    issue_number=comment.issue_number,
                    is_pr=is_pr,
                    item_title=item_title,
                    author=comment.author,
                    summary=signal.summary or _clean_snippet(comment.body, max_len=240),
                    details=signal.details,
                    html_url=signal.html_url or html_url,
                    action_hint=signal.action_hint,
                    dedupe_key=dedupe_key,
                    created_at=comment.created_at or utc_now_iso(),
                )
                return ev if self._emit_event(ev, notify=True) else None

        snippet = _clean_snippet(comment.body, max_len=260)
        if not snippet:
            return None

        # 1. CI bot comment classification (e.g. Jenkins posting build result on PR)
        if self._is_ci_author(comment.author):
            if not (ci_relevant or mentioned):
                return None
            ci_kind = _classify_ci_comment(comment.body)
            if ci_kind == "pending":
                return None
            if ci_kind == "failed":
                if not self.inbox_cfg.notify_ci_failure:
                    return None
                ev = ForgeEvent(
                    event_type="ci_failed",
                    repo_key=repo_cfg.repo_key,
                    repo_slug=repo_cfg.slug,
                    issue_number=comment.issue_number,
                    is_pr=is_pr,
                    item_title=item_title,
                    author=comment.author,
                    summary=f"结果：{snippet}",
                    html_url=html_url,
                    action_hint=f"{repo_short} #{comment.issue_number} debug 分析 CI 失败原因",
                    dedupe_key=dedupe_key,
                    created_at=comment.created_at or utc_now_iso(),
                )
                return ev if self._emit_event(ev, notify=True) else None
            if ci_kind == "passed":
                if not self.inbox_cfg.notify_ci_success:
                    return None
                ev = ForgeEvent(
                    event_type="ci_passed",
                    repo_key=repo_cfg.repo_key,
                    repo_slug=repo_cfg.slug,
                    issue_number=comment.issue_number,
                    is_pr=is_pr,
                    item_title=item_title,
                    author=comment.author,
                    summary=f"结果：{snippet}",
                    html_url=html_url,
                    dedupe_key=dedupe_key,
                    created_at=comment.created_at or utc_now_iso(),
                )
                return ev if self._emit_event(ev, notify=True) else None

        # 2. Direct @mention (even outside my own PRs/Issues)
        if mentioned and self.inbox_cfg.notify_mentions:
            ev = ForgeEvent(
                event_type="mention",
                repo_key=repo_cfg.repo_key,
                repo_slug=repo_cfg.slug,
                issue_number=comment.issue_number,
                is_pr=is_pr,
                item_title=item_title,
                author=comment.author,
                summary=f"内容：{snippet}",
                html_url=html_url,
                action_hint=f"{repo_short} #{comment.issue_number} ask 结合代码回答楼上问题",
                dedupe_key=dedupe_key,
                created_at=comment.created_at or utc_now_iso(),
            )
            return ev if self._emit_event(ev, notify=True) else None

        # 3. Comment on a relevant PR/Issue
        if relevant_item and self.inbox_cfg.notify_comments:
            ev = ForgeEvent(
                event_type="comment",
                repo_key=repo_cfg.repo_key,
                repo_slug=repo_cfg.slug,
                issue_number=comment.issue_number,
                is_pr=is_pr,
                item_title=item_title,
                author=comment.author,
                summary=f"内容：{snippet}",
                html_url=html_url,
                action_hint=f"{repo_short} #{comment.issue_number} ask 查看并回应最新评论",
                dedupe_key=dedupe_key,
                created_at=comment.created_at or utc_now_iso(),
            )
            return ev if self._emit_event(ev, notify=True) else None

        return None

    def poll_once(self) -> int:
        """Scan open PRs across all repos (plus optional GitHub global notifications)."""
        if not self.inbox_cfg.enabled:
            return 0
        total_emitted = 0
        for repo_cfg in self.config.repos:
            try:
                total_emitted += self._poll_repo_prs(repo_cfg)
            except Exception as exc:
                logger.warning("Inbox PR poll failed for %s: %s", repo_cfg.repo_key, exc)
        if self.inbox_cfg.github_global_notifications:
            try:
                total_emitted += self._poll_github_notifications()
            except Exception as exc:
                logger.warning("Inbox GitHub global notifications poll failed: %s", exc)
        return total_emitted

    def _poll_repo_prs(self, repo_cfg: RepoConfig) -> int:
        provider_cfg = self.config.providers.get(repo_cfg.provider)
        provider = self.providers.get(repo_cfg.provider)
        if provider_cfg is None or provider is None:
            return 0

        repo_key = repo_cfg.repo_key
        watch_users = self._watch_users_for(provider_cfg)
        baseline_kv_key = f"inbox_baseline:{repo_key}"
        is_baseline = self.store.get_kv(baseline_kv_key) is None

        try:
            open_prs = provider.list_open_prs(repo_cfg.slug, limit=50)
        except ProviderError as exc:
            logger.warning("Inbox list_open_prs failed for %s: %s", repo_key, exc)
            return 0

        for pr in open_prs:
            self._cache_item(repo_key, pr)

        touched = self._touched_issues(repo_key)
        emitted = 0
        for pr in open_prs:
            if self.session_ledger is not None and pr.head_branch:
                try:
                    self.session_ledger.bind_pr(
                        repo_cfg.slug,
                        pr.head_branch,
                        pr.number,
                        pr_title=pr.title,
                        pr_url=pr.html_url,
                        pr_state=pr.state,
                    )
                except Exception as exc:
                    logger.debug(
                        "Failed to backfill session PR link for %s#%d: %s",
                        repo_cfg.slug,
                        pr.number,
                        exc,
                    )
            if not self._is_item_relevant(repo_key, pr, watch_users, touched=touched):
                continue

            if self.inbox_cfg.notify_review_requested:
                emitted += self._check_review_requested(
                    repo_cfg, pr, watch_users, is_baseline=is_baseline
                )

            if self.inbox_cfg.notify_reviews:
                emitted += self._check_pr_reviews(
                    repo_cfg, provider, pr, watch_users, is_baseline=is_baseline
                )

            if (
                pr.head_sha
                and (self.inbox_cfg.notify_ci_failure or self.inbox_cfg.notify_ci_success)
                and self._is_ci_relevant(repo_key, pr, watch_users, touched=touched)
            ):
                emitted += self._check_pr_ci(
                    repo_cfg, provider, pr, is_baseline=is_baseline
                )

        if self.session_ledger is not None:
            emitted += self._check_tracked_pr_transitions(
                repo_cfg,
                provider,
                open_pr_numbers={pr.number for pr in open_prs},
                is_baseline=is_baseline,
            )

        if self.inbox_cfg.notify_reviews or self.inbox_cfg.notify_mentions:
            emitted += self._poll_repo_review_comments(
                repo_cfg, provider_cfg, provider, watch_users, touched=touched, is_baseline=is_baseline
            )

        if is_baseline:
            self.store.set_kv(baseline_kv_key, utc_now_iso())
            logger.info(
                "Initialized inbox baseline for %s (%d open PR(s) scanned)",
                repo_key,
                len(open_prs),
            )
        return emitted

    def _poll_repo_review_comments(
        self,
        repo_cfg: RepoConfig,
        provider_cfg: ProviderConfig,
        provider: ForgeProvider,
        watch_users: frozenset[str],
        *,
        touched: set[int],
        is_baseline: bool,
    ) -> int:
        """Capture standalone PR inline review replies (GitHub `/pulls/comments`) not in `/issues/comments`."""
        repo_key = repo_cfg.repo_key
        cursor_key = f"inbox_review_comment_cursor:{repo_key}"
        saved = self.store.get_kv(cursor_key)
        if saved is None:
            self.store.set_kv(cursor_key, utc_now_iso())
            return 0
        cursor_iso = saved[0]
        try:
            recent = provider.list_recent_review_comments(repo_cfg.slug, cursor_iso, limit=50)
        except ProviderError as exc:
            logger.debug("Inbox list_recent_review_comments failed for %s: %s", repo_key, exc)
            return 0
        if not recent:
            return 0

        emitted = 0
        max_ts = cursor_iso
        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        for pr_num, rc in recent:
            if rc.created_at and rc.created_at > max_ts:
                max_ts = rc.created_at
            if is_baseline:
                continue
            author_low = rc.author.strip().lower()
            if not author_low or author_low in watch_users or author_low in self._ignore_authors_lower:
                continue
            if is_bot_reply(rc.body, self.config.general.reply_marker):
                continue
            if self._is_ignored_body(rc.body):
                continue
            # Avoid duplicating comments already bundled inside a PullReview notification.
            if rc.review_id and self.store.is_inbox_seen(f"review:{repo_key}:{pr_num}:{rc.review_id}"):
                continue
            dedupe_key = f"review_comment:{repo_key}:{rc.id}"
            if self.store.is_inbox_seen(dedupe_key):
                continue

            mentioned = self._mentions_any(rc.body, watch_users)
            item = self._get_item_cached(repo_cfg, provider, pr_num)
            relevant = (
                self._is_item_relevant(repo_key, item, watch_users, touched=touched)
                if item is not None
                else False
            )
            if not (mentioned and self.inbox_cfg.notify_mentions) and not (
                relevant and self.inbox_cfg.notify_reviews
            ):
                continue

            loc = rc.path.rsplit("/", 1)[-1] if rc.path else "file"
            if rc.line:
                loc = f"{loc}:{rc.line}"
            snippet = _clean_snippet(rc.body, max_len=240)
            if not snippet:
                continue
            ev_type = "mention" if mentioned and self.inbox_cfg.notify_mentions else "review_comment"
            ev = ForgeEvent(
                event_type=ev_type,
                repo_key=repo_key,
                repo_slug=repo_cfg.slug,
                issue_number=pr_num,
                is_pr=True,
                item_title=item.title if item is not None else "",
                author=rc.author,
                summary=f"行内回复（{loc}）：{snippet}",
                html_url=rc.html_url or (item.html_url if item is not None else ""),
                action_hint=f"{repo_short} #{pr_num} fix 根据 review 意见修改",
                dedupe_key=dedupe_key,
                created_at=rc.created_at or utc_now_iso(),
            )
            if self._emit_event(ev, notify=True):
                emitted += 1

        if max_ts != cursor_iso:
            self.store.set_kv(cursor_key, max_ts)
        return emitted

    def _poll_github_notifications(self) -> int:
        """Poll GitHub `/notifications` across all repos for high-signal reasons without duplicating watched repos."""
        allowed_reasons = frozenset(r.lower() for r in self.inbox_cfg.github_notification_reasons)
        if not allowed_reasons:
            return 0

        repos_by_provider: dict[str, set[str]] = {}
        for rc in self.config.repos:
            repos_by_provider.setdefault(rc.provider, set()).add(rc.slug.lower())

        emitted = 0
        for pname, pcfg in self.config.providers.items():
            if pcfg.type != "github":
                continue
            provider = self.providers.get(pname)
            if provider is None:
                continue
            cursor_key = f"inbox_gh_notif_cursor:{pname}"
            saved = self.store.get_kv(cursor_key)
            if saved is None:
                self.store.set_kv(cursor_key, utc_now_iso())
                logger.info("Initialized GitHub global notifications baseline for provider '%s'", pname)
                continue

            cursor_iso = saved[0]
            try:
                notifs = provider.list_notifications(
                    cursor_iso,
                    participating=self.inbox_cfg.github_participating_only,
                    limit=50,
                )
            except ProviderError as exc:
                logger.warning("GitHub global notifications failed for '%s': %s", pname, exc)
                continue

            watched_slugs = repos_by_provider.get(pname, set())
            max_ts = cursor_iso
            for n in notifs:
                if n.updated_at and n.updated_at > max_ts:
                    max_ts = n.updated_at
                if not n.unread or n.reason not in allowed_reasons:
                    continue
                # Skip notifications already covered with richer detail by repo-level watcher.
                if n.repo_slug.lower() in watched_slugs and n.reason in (
                    "comment",
                    "author",
                    "mention",
                    "review_requested",
                    "ci_activity",
                ):
                    continue
                dedupe_key = f"gh_notif:{pname}:{n.id}:{n.updated_at}"
                if self.store.is_inbox_seen(dedupe_key):
                    continue

                if n.reason == "mention":
                    ev_type = "mention"
                    summary = "你在该主题中被 @提及。"
                elif n.reason == "review_requested":
                    ev_type = "review_requested"
                    summary = "你已被邀请 Review 该 PR。"
                elif n.reason == "assign":
                    ev_type = "comment"
                    summary = "该主题已指派给你。"
                elif n.reason == "ci_activity":
                    ev_type = "ci_failed"
                    summary = "CI 工作流状态有更新，请查看详情。"
                else:
                    ev_type = "comment"
                    summary = f"有新的互动动态（{n.reason}）。"

                ev = ForgeEvent(
                    event_type=ev_type,
                    repo_key=f"{pname}:{n.repo_slug}",
                    repo_slug=n.repo_slug,
                    issue_number=n.subject_number,
                    is_pr=(n.subject_type.lower() == "pullrequest"),
                    item_title=n.subject_title,
                    author="",
                    summary=summary,
                    html_url=n.html_url,
                    dedupe_key=dedupe_key,
                    created_at=n.updated_at or utc_now_iso(),
                )
                if self._emit_event(ev, notify=True):
                    emitted += 1

            if max_ts != cursor_iso:
                self.store.set_kv(cursor_key, max_ts)
        return emitted

    def _check_review_requested(
        self,
        repo_cfg: RepoConfig,
        pr: IssueOrPR,
        watch_users: frozenset[str],
        *,
        is_baseline: bool,
    ) -> int:
        if pr.author.strip().lower() in watch_users:
            return 0
        if not any(u.strip().lower() in watch_users for u in pr.requested_reviewers):
            return 0
        dedupe_key = f"review_req:{repo_cfg.repo_key}:{pr.number}"
        if self.store.is_inbox_seen(dedupe_key):
            return 0
        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        ev = ForgeEvent(
            event_type="review_requested",
            repo_key=repo_cfg.repo_key,
            repo_slug=repo_cfg.slug,
            issue_number=pr.number,
            is_pr=True,
            item_title=pr.title,
            author=pr.author,
            summary="你已被邀请为该 PR 的 Reviewer。",
            html_url=pr.html_url,
            action_hint=f"{repo_short} #{pr.number} review",
            dedupe_key=dedupe_key,
            created_at=pr.updated_at or utc_now_iso(),
        )
        ok = self._emit_event(ev, notify=not is_baseline)
        return 1 if (ok and not is_baseline) else 0

    def _check_pr_reviews(
        self,
        repo_cfg: RepoConfig,
        provider: ForgeProvider,
        pr: IssueOrPR,
        watch_users: frozenset[str],
        *,
        is_baseline: bool,
    ) -> int:
        try:
            reviews = provider.list_pr_reviews(repo_cfg.slug, pr.number)
        except ProviderError as exc:
            logger.debug("Inbox list_pr_reviews failed for %s #%d: %s", repo_cfg.slug, pr.number, exc)
            return 0

        emitted = 0
        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        for rv in reviews:
            if rv.dismissed or rv.state in ("PENDING", "REQUEST_REVIEW", ""):
                continue
            author_low = rv.author.strip().lower()
            if not author_low or author_low in watch_users or author_low in self._ignore_authors_lower:
                continue

            dedupe_key = f"review:{repo_cfg.repo_key}:{pr.number}:{rv.id}"
            if self.store.is_inbox_seen(dedupe_key):
                continue

            if is_baseline:
                placeholder_ev = ForgeEvent(
                    event_type="review_comment",
                    repo_key=repo_cfg.repo_key,
                    repo_slug=repo_cfg.slug,
                    issue_number=pr.number,
                    is_pr=True,
                    item_title=pr.title,
                    author=rv.author,
                    summary="",
                    html_url=rv.html_url or pr.html_url,
                    dedupe_key=dedupe_key,
                    created_at=rv.submitted_at or utc_now_iso(),
                )
                self._emit_event(placeholder_ev, notify=False)
                continue

            inline: list[ReviewInlineComment] = list(rv.inline_comments)
            if not inline and (rv.comments_count is None or rv.comments_count > 0):
                try:
                    inline = provider.list_review_comments(repo_cfg.slug, pr.number, rv.id)
                except ProviderError as exc:
                    logger.debug(
                        "Inbox list_review_comments failed for %s #%d review %s: %s",
                        repo_cfg.slug,
                        pr.number,
                        rv.id,
                        exc,
                    )
                    inline = []

            body_clean = _clean_snippet(rv.body, max_len=240)
            if rv.state == "COMMENT" and not body_clean and not inline:
                # Ignore empty system/placeholder COMMENT review rows.
                self._emit_event(
                    ForgeEvent(
                        event_type="review_comment",
                        repo_key=repo_cfg.repo_key,
                        repo_slug=repo_cfg.slug,
                        issue_number=pr.number,
                        is_pr=True,
                        item_title=pr.title,
                        author=rv.author,
                        summary="",
                        html_url=rv.html_url or pr.html_url,
                        dedupe_key=dedupe_key,
                        created_at=rv.submitted_at or utc_now_iso(),
                    ),
                    notify=False,
                )
                continue

            ev = self._build_review_event(
                repo_cfg=repo_cfg,
                repo_short=repo_short,
                pr=pr,
                review=rv,
                body_clean=body_clean,
                inline=inline,
                dedupe_key=dedupe_key,
            )
            if self._emit_event(ev, notify=True):
                emitted += 1
        return emitted

    def _build_review_event(
        self,
        *,
        repo_cfg: RepoConfig,
        repo_short: str,
        pr: IssueOrPR,
        review: PullReview,
        body_clean: str,
        inline: list[ReviewInlineComment],
        dedupe_key: str,
    ) -> ForgeEvent:
        if review.state == "APPROVED":
            ev_type = "review_approved"
            summary = f"总评：{body_clean}" if body_clean else "已批准（Approved）。"
            action_hint = ""
        elif review.state == "REQUEST_CHANGES":
            ev_type = "review_changes"
            summary = f"总评：{body_clean}" if body_clean else "要求修改代码。"
            action_hint = f"{repo_short} #{pr.number} fix 根据 review 意见修改"
        else:
            ev_type = "review_comment"
            summary = f"总评：{body_clean}" if body_clean else f"发表了 {len(inline)} 条行内 Review 意见："
            action_hint = f"{repo_short} #{pr.number} fix 根据 review 意见修改"

        max_items = self.inbox_cfg.max_inline_comments
        details: list[str] = []
        for ic in inline[:max_items]:
            loc = ic.path.rsplit("/", 1)[-1] if ic.path else "file"
            if ic.line:
                loc = f"{loc}:{ic.line}"
            ic_body = _clean_snippet(ic.body, max_len=140)
            if ic_body:
                details.append(f"• {loc} — {ic_body}")
        if len(inline) > max_items:
            details.append(f"… 其余 {len(inline) - max_items} 条行内意见请查看链接")

        return ForgeEvent(
            event_type=ev_type,
            repo_key=repo_cfg.repo_key,
            repo_slug=repo_cfg.slug,
            issue_number=pr.number,
            is_pr=True,
            item_title=pr.title,
            author=review.author,
            summary=summary,
            details=tuple(details),
            html_url=review.html_url or pr.html_url,
            action_hint=action_hint,
            dedupe_key=dedupe_key,
            created_at=review.submitted_at or utc_now_iso(),
        )

    def _check_pr_ci(
        self,
        repo_cfg: RepoConfig,
        provider: ForgeProvider,
        pr: IssueOrPR,
        *,
        is_baseline: bool,
    ) -> int:
        try:
            checks = provider.list_commit_checks(repo_cfg.slug, pr.head_sha)
        except ProviderError as exc:
            logger.debug("Inbox list_commit_checks failed for %s #%d: %s", repo_cfg.slug, pr.number, exc)
            return 0
        if not checks:
            return 0

        failed: list[CheckStatus] = []
        pending: list[CheckStatus] = []
        passed: list[CheckStatus] = []
        for chk in checks:
            st = chk.state.lower()
            if st in _IGNORED_CHECK_STATES:
                continue
            if st in _FAILED_STATES:
                failed.append(chk)
            elif st in _PENDING_STATES:
                pending.append(chk)
            elif st in _PASSED_STATES:
                passed.append(chk)
            else:
                pending.append(chk)

        kv_key = f"inbox_ci:{repo_cfg.repo_key}:{pr.number}"
        state = self._load_ci_state(kv_key)
        if state.get("head_sha") != pr.head_sha:
            state = {
                "head_sha": pr.head_sha,
                "notified_failed": [],
                "all_passed_notified": False,
                "first_all_passed_ts": 0.0,
            }

        failed_names = {c.context for c in failed}
        all_passed_now = (not failed) and (not pending) and bool(passed)

        if is_baseline:
            state["notified_failed"] = sorted(failed_names)
            state["all_passed_notified"] = all_passed_now
            state["first_all_passed_ts"] = self._clock() if all_passed_now else 0.0
            self._save_ci_state(kv_key, state)
            return 0

        # Allow re-alert if a previously failed check re-runs (pending) or recovers (passed).
        prev_notified_failed = [
            name for name in state.get("notified_failed", []) if name in failed_names
        ]
        prev_failed_set = set(prev_notified_failed)
        newly_failed = [c for c in failed if c.context not in prev_failed_set]

        emitted = 0
        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        now_ts = self._clock()

        if newly_failed and self.inbox_cfg.notify_ci_failure:
            details: list[str] = []
            for chk in newly_failed[:6]:
                desc = f" ({chk.description[:60]})" if chk.description else ""
                details.append(f"• {chk.context}{desc}")
                if chk.target_url:
                    details.append(f"  {chk.target_url}")
            if len(newly_failed) > 6:
                details.append(f"… 其余 {len(newly_failed) - 6} 个失败项请查看 PR")
            details.append(
                f"状态汇总：失败 {len(failed)} · 通过 {len(passed)} · 运行中 {len(pending)}"
            )
            failed_sig = ",".join(sorted(c.context for c in newly_failed))
            # Unique per SHA + failed batch + timestamp suffix only when re-run after recovery
            dedupe_key = f"ci_fail:{repo_cfg.repo_key}:{pr.number}:{pr.head_sha[:12]}:{failed_sig}:{int(now_ts)}"
            ev = ForgeEvent(
                event_type="ci_failed",
                repo_key=repo_cfg.repo_key,
                repo_slug=repo_cfg.slug,
                issue_number=pr.number,
                is_pr=True,
                item_title=pr.title,
                author="",
                summary="失败项：",
                details=tuple(details),
                html_url=pr.html_url,
                action_hint=f"{repo_short} #{pr.number} debug 分析 CI 失败原因",
                dedupe_key=dedupe_key,
                created_at=utc_now_iso(),
            )
            if self._emit_event(ev, notify=True):
                emitted += 1
            prev_notified_failed = sorted(prev_failed_set | {c.context for c in newly_failed})
            state["all_passed_notified"] = False
            state["first_all_passed_ts"] = 0.0

        state["notified_failed"] = prev_notified_failed

        if all_passed_now:
            if self.inbox_cfg.notify_ci_success and not state.get("all_passed_notified"):
                first_ts = float(state.get("first_all_passed_ts") or 0.0)
                if first_ts <= 0.0:
                    first_ts = now_ts
                    state["first_all_passed_ts"] = first_ts
                if (now_ts - first_ts) >= self.inbox_cfg.ci_pass_settle_sec:
                    names_str = "、".join(c.context for c in passed[:6])
                    if len(passed) > 6:
                        names_str += f" 等 {len(passed)} 项"
                    dedupe_key = f"ci_pass:{repo_cfg.repo_key}:{pr.number}:{pr.head_sha[:12]}"
                    ev = ForgeEvent(
                        event_type="ci_passed",
                        repo_key=repo_cfg.repo_key,
                        repo_slug=repo_cfg.slug,
                        issue_number=pr.number,
                        is_pr=True,
                        item_title=pr.title,
                        author="",
                        summary=f"已通过（{len(passed)}/{len(passed)}）：{names_str}",
                        html_url=pr.html_url,
                        dedupe_key=dedupe_key,
                        created_at=utc_now_iso(),
                    )
                    if self._emit_event(ev, notify=True):
                        emitted += 1
                    state["all_passed_notified"] = True
        else:
            state["first_all_passed_ts"] = 0.0
            if failed or pending:
                state["all_passed_notified"] = False

        self._save_ci_state(kv_key, state)
        return emitted

    def _check_tracked_pr_transitions(
        self,
        repo_cfg: RepoConfig,
        provider: ForgeProvider,
        *,
        open_pr_numbers: set[int],
        is_baseline: bool,
    ) -> int:
        """Detect tracked open PRs that have been merged or closed and emit concise alerts."""
        if self.session_ledger is None:
            return 0
        try:
            tracked_open = self.session_ledger.list_branches(
                repo_slug=repo_cfg.slug,
                pr_only=True,
                open_only=True,
                limit=100,
            )
        except Exception as exc:
            logger.debug("Failed to query tracked open PRs for %s: %s", repo_cfg.slug, exc)
            return 0

        emitted = 0
        repo_short = repo_cfg.slug.rsplit("/", 1)[-1]
        for tb in tracked_open:
            if tb.pr_number is None or tb.pr_number in open_pr_numbers:
                continue
            try:
                item = provider.get_issue_or_pr(repo_cfg.slug, tb.pr_number)
            except ProviderError as exc:
                logger.debug(
                    "Inbox PR state check failed for %s #%d: %s",
                    repo_cfg.slug,
                    tb.pr_number,
                    exc,
                )
                continue
            new_state = (item.state or "").strip().lower()
            if new_state == "open" or not new_state:
                continue

            try:
                self.session_ledger.bind_pr(
                    repo_cfg.slug,
                    tb.branch,
                    tb.pr_number,
                    pr_title=item.title or tb.pr_title,
                    pr_url=item.html_url or tb.pr_url,
                    pr_state=new_state,
                )
            except Exception as exc:
                logger.debug(
                    "Failed to update PR state in ledger for %s #%d -> %s: %s",
                    repo_cfg.slug,
                    tb.pr_number,
                    new_state,
                    exc,
                )

            if not self.inbox_cfg.notify_pr_merged:
                continue

            ev_type = "pr_merged" if new_state == "merged" else "pr_closed"
            status_tag = "merged" if new_state == "merged" else "closed"
            sess = tb.latest_session
            host_label = sess.host_id if sess is not None else "unknown"
            details: list[str] = [f"分支：{tb.branch} · 可关闭对应终端会话或清理 worktree"]
            if sess is not None and sess.cwd:
                details.append(f"目录：{sess.cwd}")
            ev = ForgeEvent(
                event_type=ev_type,
                repo_key=repo_cfg.repo_key,
                repo_slug=repo_cfg.slug,
                issue_number=tb.pr_number,
                is_pr=True,
                item_title=item.title or tb.pr_title,
                author="",
                summary=f"{repo_short} #{tb.pr_number} {status_tag} {host_label}",
                details=tuple(details),
                html_url=item.html_url or tb.pr_url,
                dedupe_key=f"pr_state:{repo_cfg.repo_key}:{tb.pr_number}:{new_state}",
                created_at=item.updated_at or utc_now_iso(),
            )
            ok = self._emit_event(ev, notify=not is_baseline)
            if ok and not is_baseline:
                emitted += 1
        return emitted

    def build_daily_digest(
        self,
        *,
        now_utc: datetime | None = None,
        host_id: str = "",
        state: str = "all",
        repo_slug: str = "",
    ) -> str:
        """Build a zero-token daily PR summary (merged cleanup list + active PR resume hints)."""
        now_dt = now_utc or datetime.now(timezone.utc)
        tz, tz_label = _resolve_digest_tz(self.inbox_cfg.daily_digest_timezone)
        local_now = now_dt.astimezone(tz)
        local_day_start_utc = local_now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).astimezone(timezone.utc)

        state_norm = (state or "all").strip().lower()
        if state_norm not in ("all", "open", "merged"):
            state_norm = "all"

        tracked_prs = (
            self.session_ledger.list_branches(
                repo_slug=repo_slug,
                pr_only=True,
                host_id=host_id,
                limit=200,
            )
            if self.session_ledger is not None
            else []
        )
        merged_today = []
        closed_today = []
        open_prs = []
        for tb in tracked_prs:
            st = (tb.pr_state or "").strip().lower()
            if st == "open":
                open_prs.append(tb)
            elif st in ("merged", "closed"):
                updated_dt = _parse_iso_utc(tb.updated_at)
                if updated_dt is not None and updated_dt >= local_day_start_utc:
                    if st == "merged":
                        merged_today.append(tb)
                    else:
                        closed_today.append(tb)

        # Index latest actionable blocker per (repo_short_lower, pr_number)
        blockers: dict[tuple[str, int], dict[str, Any]] = {}
        try:
            recent_events = self.store.list_recent_inbox_events(limit=100, only_notified=True)
        except Exception:
            recent_events = []
        blocker_types = {"ci_failed", "approval_blocked", "review_changes", "review_comment"}
        for row in recent_events:
            ev_type = str(row.get("event_type") or "")
            if ev_type not in blocker_types:
                continue
            repo_key = str(row.get("repo_key") or "")
            ev_repo_slug = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
            repo_short = ev_repo_slug.rsplit("/", 1)[-1].lower()
            num = int(row.get("issue_number") or 0)
            if repo_short and num > 0 and (repo_short, num) not in blockers:
                blockers[(repo_short, num)] = row

        filter_tags: list[str] = []
        if state_norm != "all":
            filter_tags.append(f"state={state_norm}")
        if repo_slug:
            filter_tags.append(f"repo={repo_slug}")
        if host_id:
            filter_tags.append(f"host={host_id}")
        filter_suffix = f" · {', '.join(filter_tags)}" if filter_tags else ""
        lines = [f"📊 每日 PR 汇总（{local_now.strftime('%Y-%m-%d')} · {tz_label}{filter_suffix}）"]

        if state_norm in ("all", "merged"):
            if merged_today:
                lines.append(f"\n✅ 今日已合入（{len(merged_today)} 个 · 可关闭终端会话/清理分支）：")
                for tb in merged_today:
                    sess = tb.latest_session
                    host_label = sess.host_id if sess else "unknown"
                    repo_short = tb.repo_slug.rsplit("/", 1)[-1]
                    lines.append(f"• {repo_short} #{tb.pr_number} · {host_label} · {tb.branch}")
                    if tb.pr_title:
                        title_s = tb.pr_title[:64] + ("…" if len(tb.pr_title) > 64 else "")
                        lines.append(f"  {title_s}")
                    if sess and sess.cwd:
                        lines.append(f"  目录：{sess.cwd}")
            else:
                lines.append("\n✅ 今日已合入：0 个")

            if closed_today:
                lines.append(f"\n🔒 今日已关闭（{len(closed_today)} 个）：")
                for tb in closed_today:
                    sess = tb.latest_session
                    host_label = sess.host_id if sess else "unknown"
                    repo_short = tb.repo_slug.rsplit("/", 1)[-1]
                    lines.append(f"• {repo_short} #{tb.pr_number} · {host_label} · {tb.branch}")

        if state_norm in ("all", "open"):
            if open_prs:
                lines.append(f"\n🔧 进行中 PR（{len(open_prs)} 个 · 附恢复指令）：")
                for tb in open_prs:
                    sess = tb.latest_session
                    host_label = sess.host_id if sess else "unknown"
                    repo_short = tb.repo_slug.rsplit("/", 1)[-1]
                    lines.append(f"• {repo_short} #{tb.pr_number} · {host_label} · {tb.branch}")
                    if tb.pr_title:
                        title_s = tb.pr_title[:64] + ("…" if len(tb.pr_title) > 64 else "")
                        lines.append(f"  {title_s}")
                    blk = blockers.get((repo_short.lower(), int(tb.pr_number or 0)))
                    if blk:
                        blk_label = _EVENT_LABELS.get(str(blk.get("event_type") or ""), "⚠️")
                        blk_sum = str(blk.get("summary") or "").splitlines()[0][:72]
                        lines.append(f"  最新阻塞：{blk_label} {blk_sum}")
                    lines.append(f"  终端接管：coding-bot attach {repo_short}#{tb.pr_number}")
                    lines.append(f"  Bot 续跑：{repo_short} #{tb.pr_number} resume")
            else:
                lines.append("\n🔧 进行中 PR：0 个")

        return "\n".join(lines)

    def maybe_send_daily_digest(self, *, now_utc: datetime | None = None) -> bool:
        """Send the scheduled daily PR digest once per local day after `daily_digest_time`."""
        if not self.inbox_cfg.enabled:
            return False
        sched = (self.inbox_cfg.daily_digest_time or "").strip()
        if not sched or ":" not in sched:
            return False
        try:
            hh_str, mm_str = sched.split(":", 1)
            target_h, target_m = int(hh_str), int(mm_str)
        except ValueError:
            return False

        now_dt = now_utc or datetime.now(timezone.utc)
        tz, _ = _resolve_digest_tz(self.inbox_cfg.daily_digest_timezone)
        local_now = now_dt.astimezone(tz)
        if (local_now.hour, local_now.minute) < (target_h, target_m):
            return False

        today_str = local_now.strftime("%Y-%m-%d")
        kv_key = "inbox_daily_digest_last_date"
        saved = self.store.get_kv(kv_key)
        if saved is not None and saved[0] == today_str:
            return False

        digest_text = self.build_daily_digest(now_utc=now_dt)
        ev = ForgeEvent(
            event_type="daily_digest",
            repo_key="digest:daily",
            repo_slug="",
            issue_number=0,
            is_pr=False,
            item_title="",
            author="",
            summary=digest_text,
            dedupe_key=f"daily_digest:{today_str}",
            created_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self._emit_event(ev, notify=True)
        self.store.set_kv(kv_key, today_str)
        return True

    def _load_ci_state(self, kv_key: str) -> dict[str, Any]:
        saved = self.store.get_kv(kv_key)
        if saved is None:
            return {}
        try:
            parsed = json.loads(saved[0])
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _save_ci_state(self, kv_key: str, state: dict[str, Any]) -> None:
        self.store.set_kv(kv_key, json.dumps(state, ensure_ascii=False))
