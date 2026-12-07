"""GitHub REST API provider."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from coding_bot.config import ProviderConfig
from coding_bot.models import (
    CheckStatus,
    Comment,
    ForgeNotification,
    IssueOrPR,
    PullReview,
    RemoteItemStatus,
    ReviewInlineComment,
    ReviewSummary,
)
from coding_bot.providers.base import ForgeProvider, ProviderError

_ISSUE_NUM_RE = re.compile(r"/(?:issues|pulls)/(\d+)$")
_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "tls handshake",
    "unexpected eof",
    "eof",
    "connection reset",
    "connection refused",
    "temporary failure",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "network error",
)


def _is_transient_github_error(exc: ProviderError) -> bool:
    if exc.status_code in (429, 502, 503, 504):
        return True
    if exc.status_code is not None and 400 <= exc.status_code < 500:
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


class GitHubProvider(ForgeProvider):
    """REST client for GitHub (github.com or GitHub Enterprise)."""

    def __init__(self, cfg: ProviderConfig, token: str, timeout_sec: int = 20) -> None:
        self.cfg = cfg
        self.token = token
        self.timeout_sec = timeout_sec
        self.base_url = cfg.base_url.rstrip("/")

    def _build_url(self, endpoint: str, query: dict[str, Any] | None = None) -> str:
        clean = endpoint.lstrip("/")
        url = f"{self.base_url}/{clean}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url

    def _web_base_url(self) -> str:
        if self.base_url == "https://api.github.com":
            return "https://github.com"
        return re.sub(r"/api/v3$", "", self.base_url)

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        retryable = method.upper() in ("GET", "PATCH", "PUT", "DELETE")
        max_attempts = 3 if retryable else 1
        last_exc: ProviderError | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return self._request_once(method, endpoint, query=query, payload=payload)
            except ProviderError as exc:
                last_exc = exc
                if attempt < max_attempts and _is_transient_github_error(exc):
                    time.sleep(1.5 * attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _request_once(
        self,
        method: str,
        endpoint: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = self._build_url(endpoint, query=query)
        data: bytes | None = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "coding-bot/0.2",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", errors="replace")
            retry_after = ""
            if exc.headers is not None:
                ra = exc.headers.get("Retry-After")
                if ra:
                    retry_after = f" (Retry-After: {ra})"
            raise ProviderError(
                f"GitHub API {method} {endpoint} failed ({exc.code}){retry_after}: {body_text[:300]}",
                status_code=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"GitHub API {method} {endpoint} network error: {exc.reason}") from exc

    @staticmethod
    def _parse_comment(item: dict[str, Any], fallback_issue_num: int = 0) -> Comment | None:
        issue_num = fallback_issue_num
        issue_url = str(item.get("issue_url") or "")
        m = _ISSUE_NUM_RE.search(issue_url)
        if m:
            issue_num = int(m.group(1))
        if issue_num <= 0:
            return None
        user = item.get("user") or {}
        return Comment(
            id=str(item.get("id", "")),
            author=str(user.get("login") or ""),
            body=str(item.get("body") or ""),
            created_at=str(item.get("created_at") or ""),
            updated_at=str(item.get("updated_at") or ""),
            issue_number=issue_num,
            html_url=str(item.get("html_url") or ""),
            is_pr_hint="/pull/" in str(item.get("html_url") or ""),
        )

    def check_auth(self) -> str:
        data = self._request("GET", "/user")
        return str((data or {}).get("login") or "")

    @staticmethod
    def _sort_key(comment: Comment) -> tuple[float, int]:
        ts = 0.0
        raw = (comment.created_at or "").strip()
        if raw:
            try:
                norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
                dt = datetime.fromisoformat(norm)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = dt.astimezone(timezone.utc).timestamp()
            except ValueError:
                pass
        return (ts, int(comment.id) if comment.id.isdigit() else 0)

    def list_recent_comments(
        self, repo_slug: str, since_iso: str, limit: int = 50
    ) -> list[Comment]:
        owner, repo = repo_slug.split("/", 1)
        per_page = max(1, min(limit, 100))
        max_pages = 20
        seen_ids: set[str] = set()
        comments: list[Comment] = []

        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"since": since_iso, "per_page": per_page}
            if page > 1:
                query["page"] = page
            data = self._request(
                "GET",
                f"/repos/{owner}/{repo}/issues/comments",
                query=query,
            )
            batch = data or []
            if not batch:
                break
            for item in batch:
                parsed = self._parse_comment(item)
                if parsed is not None and parsed.id not in seen_ids:
                    seen_ids.add(parsed.id)
                    comments.append(parsed)
            if len(batch) < per_page:
                break

        comments.sort(key=self._sort_key)
        return comments

    @staticmethod
    def _extract_usernames(users_obj: Any, fallback_single: Any = None) -> tuple[str, ...]:
        names: list[str] = []
        seen: set[str] = set()
        candidates = list(users_obj) if isinstance(users_obj, list) else []
        if isinstance(fallback_single, dict):
            candidates.append(fallback_single)
        for u in candidates:
            if not isinstance(u, dict):
                continue
            uname = str(u.get("login") or "").strip()
            if uname and uname.lower() not in seen:
                seen.add(uname.lower())
                names.append(uname)
        return tuple(names)

    def _parse_pr(self, repo_slug: str, pr: dict[str, Any], fallback_num: int = 0) -> IssueOrPR:
        user = pr.get("user") or {}
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_repo = head.get("repo") or {}
        base_repo = base.get("repo") or {}
        raw_state = str(pr.get("state") or "open").strip().lower()
        is_merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
        pr_state = "merged" if (raw_state == "closed" and is_merged) else (raw_state or "open")
        return IssueOrPR(
            number=int(pr.get("number", fallback_num)),
            title=str(pr.get("title") or ""),
            body=str(pr.get("body") or ""),
            author=str(user.get("login") or ""),
            is_pr=True,
            state=pr_state,
            html_url=str(pr.get("html_url") or ""),
            head_branch=str(head.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            base_branch=str(base.get("ref") or ""),
            base_sha=str(base.get("sha") or ""),
            head_clone_url=str(head_repo.get("clone_url") or self.repo_clone_url(repo_slug)),
            base_clone_url=str(base_repo.get("clone_url") or self.repo_clone_url(repo_slug)),
            assignees=self._extract_usernames(pr.get("assignees"), pr.get("assignee")),
            requested_reviewers=self._extract_usernames(pr.get("requested_reviewers")),
            draft=bool(pr.get("draft")),
            updated_at=str(pr.get("updated_at") or ""),
        )

    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        owner, repo = repo_slug.split("/", 1)
        issue = self._request("GET", f"/repos/{owner}/{repo}/issues/{number}")
        if "pull_request" in (issue or {}):
            pr = self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}")
            return self._parse_pr(repo_slug, pr or {}, fallback_num=number)

        repo_info = self._request("GET", f"/repos/{owner}/{repo}")
        default_branch = str((repo_info or {}).get("default_branch") or "main")
        clone_url = str((repo_info or {}).get("clone_url") or self.repo_clone_url(repo_slug))
        user = (issue or {}).get("user") or {}
        return IssueOrPR(
            number=int(issue.get("number", number)),
            title=str(issue.get("title") or ""),
            body=str(issue.get("body") or ""),
            author=str(user.get("login") or ""),
            is_pr=False,
            state=str(issue.get("state") or "open"),
            html_url=str(issue.get("html_url") or ""),
            base_branch=default_branch,
            base_clone_url=clone_url,
            head_clone_url=clone_url,
            assignees=self._extract_usernames(issue.get("assignees"), issue.get("assignee")),
            updated_at=str(issue.get("updated_at") or ""),
        )

    def list_thread_comments(
        self, repo_slug: str, number: int, limit: int = 30
    ) -> list[Comment]:
        owner, repo = repo_slug.split("/", 1)
        data = self._request(
            "GET",
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            query={"per_page": min(limit, 100)},
        )
        comments: list[Comment] = []
        for item in data or []:
            parsed = self._parse_comment(item, fallback_issue_num=number)
            if parsed is not None:
                comments.append(parsed)
        return comments[-limit:]

    def post_comment(self, repo_slug: str, number: int, body: str) -> str:
        owner, repo = repo_slug.split("/", 1)
        res = self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            payload={"body": body},
        )
        return str((res or {}).get("id") or "")

    def update_comment(
        self,
        repo_slug: str,
        comment_id: str,
        body: str,
        fallback_issue_number: int | None = None,
    ) -> str:
        owner, repo = repo_slug.split("/", 1)
        try:
            res = self._request(
                "PATCH",
                f"/repos/{owner}/{repo}/issues/comments/{comment_id}",
                payload={"body": body},
            )
            return str((res or {}).get("id") or comment_id)
        except ProviderError as exc:
            if exc.status_code in (403, 404, 405) and fallback_issue_number is not None:
                return self.post_comment(repo_slug, fallback_issue_number, body)
            raise

    def create_draft_pr(
        self, repo_slug: str, title: str, body: str, head: str, base: str
    ) -> tuple[int, str]:
        owner, repo = repo_slug.split("/", 1)
        res = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            payload={
                "title": title,
                "body": body,
                "head": head,
                "base": base,
                "draft": True,
            },
        )
        return int(res["number"]), str(res.get("html_url") or "")

    def repo_clone_url(self, repo_slug: str) -> str:
        return f"{self._web_base_url()}/{repo_slug}.git"

    def list_open_prs(self, repo_slug: str, limit: int = 50) -> list[IssueOrPR]:
        owner, repo = repo_slug.split("/", 1)
        per_page = max(1, min(limit, 100))
        max_pages = 4
        seen_nums: set[int] = set()
        prs: list[IssueOrPR] = []
        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"state": "open", "per_page": per_page}
            if page > 1:
                query["page"] = page
            data = self._request("GET", f"/repos/{owner}/{repo}/pulls", query=query)
            batch = data if isinstance(data, list) else []
            if not batch:
                break
            for item in batch:
                if not isinstance(item, dict):
                    continue
                parsed = self._parse_pr(repo_slug, item)
                if parsed.number > 0 and parsed.number not in seen_nums:
                    seen_nums.add(parsed.number)
                    prs.append(parsed)
            if len(batch) < per_page:
                break
        return prs

    def list_pr_reviews(self, repo_slug: str, pr_number: int) -> list[PullReview]:
        owner, repo = repo_slug.split("/", 1)
        data = self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews")
        reviews: list[PullReview] = []
        for rv in data if isinstance(data, list) else []:
            if not isinstance(rv, dict):
                continue
            rid = str(rv.get("id") or "").strip()
            if not rid:
                continue
            raw_state = str(rv.get("state") or "").upper()
            if raw_state == "CHANGES_REQUESTED":
                norm_state = "REQUEST_CHANGES"
            elif raw_state == "COMMENTED":
                norm_state = "COMMENT"
            else:
                norm_state = raw_state
            author = str((rv.get("user") or {}).get("login") or "").strip()
            reviews.append(
                PullReview(
                    id=rid,
                    author=author,
                    state=norm_state,
                    body=str(rv.get("body") or "").strip(),
                    submitted_at=str(rv.get("submitted_at") or ""),
                    commit_id=str(rv.get("commit_id") or ""),
                    dismissed=(raw_state == "DISMISSED"),
                    comments_count=None,
                    html_url=str(rv.get("html_url") or ""),
                )
            )
        return reviews

    def list_review_comments(
        self, repo_slug: str, pr_number: int, review_id: str
    ) -> list[ReviewInlineComment]:
        owner, repo = repo_slug.split("/", 1)
        try:
            data = self._request(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews/{review_id}/comments",
            )
        except ProviderError as exc:
            if exc.status_code == 404:
                return []
            raise
        comments: list[ReviewInlineComment] = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            body = str(item.get("body") or "").strip()
            if not body:
                continue
            line: int | None = None
            for lk in ("line", "original_line", "position"):
                lv = item.get(lk)
                if isinstance(lv, int) and lv > 0:
                    line = lv
                    break
            author = str((item.get("user") or {}).get("login") or "").strip()
            comments.append(
                ReviewInlineComment(
                    id=str(item.get("id") or ""),
                    path=str(item.get("path") or "").strip(),
                    line=line,
                    body=body,
                    author=author,
                    html_url=str(item.get("html_url") or ""),
                    review_id=str(item.get("pull_request_review_id") or review_id),
                    created_at=str(item.get("created_at") or ""),
                )
            )
        return comments

    def list_recent_review_comments(
        self, repo_slug: str, since_iso: str, limit: int = 50
    ) -> list[tuple[int, ReviewInlineComment]]:
        owner, repo = repo_slug.split("/", 1)
        per_page = max(1, min(limit, 100))
        max_pages = 5
        seen_ids: set[str] = set()
        results: list[tuple[int, ReviewInlineComment]] = []
        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"since": since_iso, "per_page": per_page}
            if page > 1:
                query["page"] = page
            data = self._request("GET", f"/repos/{owner}/{repo}/pulls/comments", query=query)
            batch = data if isinstance(data, list) else []
            if not batch:
                break
            for item in batch:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("id") or "").strip()
                body = str(item.get("body") or "").strip()
                if not cid or not body or cid in seen_ids:
                    continue
                pr_url = str(item.get("pull_request_url") or "")
                m = _ISSUE_NUM_RE.search(pr_url)
                if not m:
                    continue
                pr_num = int(m.group(1))
                line: int | None = None
                for lk in ("line", "original_line", "position"):
                    lv = item.get(lk)
                    if isinstance(lv, int) and lv > 0:
                        line = lv
                        break
                author = str((item.get("user") or {}).get("login") or "").strip()
                seen_ids.add(cid)
                results.append(
                    (
                        pr_num,
                        ReviewInlineComment(
                            id=cid,
                            path=str(item.get("path") or "").strip(),
                            line=line,
                            body=body,
                            author=author,
                            html_url=str(item.get("html_url") or ""),
                            review_id=str(item.get("pull_request_review_id") or ""),
                            created_at=str(item.get("created_at") or ""),
                        ),
                    )
                )
            if len(batch) < per_page:
                break
        return results

    def list_notifications(
        self,
        since_iso: str = "",
        *,
        participating: bool = True,
        limit: int = 50,
    ) -> list[ForgeNotification]:
        query: dict[str, Any] = {
            "participating": "true" if participating else "false",
            "per_page": max(1, min(limit, 50)),
        }
        if since_iso:
            query["since"] = since_iso
        data = self._request("GET", "/notifications", query=query)
        web_base = self._web_base_url()
        out: list[ForgeNotification] = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            nid = str(item.get("id") or "").strip()
            if not nid:
                continue
            repo = item.get("repository") or {}
            repo_slug = str(repo.get("full_name") or "").strip()
            subject = item.get("subject") or {}
            subj_type = str(subject.get("type") or "").strip()
            subj_title = str(subject.get("title") or "").strip()
            subj_url = str(subject.get("url") or "").strip()
            num = 0
            m = _ISSUE_NUM_RE.search(subj_url)
            if m:
                num = int(m.group(1))
            html_url = ""
            if repo_slug and num > 0:
                kind_seg = "pull" if subj_type.lower() == "pullrequest" else "issues"
                html_url = f"{web_base}/{repo_slug}/{kind_seg}/{num}"
            elif repo_slug:
                html_url = str(repo.get("html_url") or f"{web_base}/{repo_slug}")
            out.append(
                ForgeNotification(
                    id=nid,
                    reason=str(item.get("reason") or "").strip().lower(),
                    repo_slug=repo_slug,
                    subject_type=subj_type,
                    subject_number=num,
                    subject_title=subj_title,
                    html_url=html_url,
                    updated_at=str(item.get("updated_at") or ""),
                    unread=bool(item.get("unread", True)),
                )
            )
        return out

    def list_commit_checks(self, repo_slug: str, commit_sha: str) -> list[CheckStatus]:
        if not commit_sha:
            return []
        owner, repo = repo_slug.split("/", 1)
        seen_ctx: dict[str, CheckStatus] = {}
        try:
            cr_resp = self._request(
                "GET", f"/repos/{owner}/{repo}/commits/{commit_sha}/check-runs"
            )
            for cr in (cr_resp or {}).get("check_runs") or []:
                if not isinstance(cr, dict):
                    continue
                name = str(cr.get("name") or "").strip()
                if not name:
                    continue
                status_val = str(cr.get("status") or "").lower()
                concl = str(cr.get("conclusion") or "").lower()
                if status_val != "completed":
                    mapped = "pending"
                elif concl in ("success", "neutral", "skipped"):
                    mapped = "success"
                elif concl in ("cancelled", "stale"):
                    mapped = "cancelled"
                else:
                    mapped = "failure"
                output_obj = cr.get("output") if isinstance(cr.get("output"), dict) else {}
                out_title = str(output_obj.get("title") or "").strip()
                desc = out_title or concl or status_val
                seen_ctx[name] = CheckStatus(
                    context=name,
                    state=mapped,
                    description=desc,
                    target_url=str(cr.get("html_url") or ""),
                )
        except ProviderError:
            pass
        try:
            st_resp = self._request(
                "GET", f"/repos/{owner}/{repo}/commits/{commit_sha}/status"
            )
            for st in (st_resp or {}).get("statuses") or []:
                if not isinstance(st, dict):
                    continue
                ctx = str(st.get("context") or "").strip()
                if ctx and ctx not in seen_ctx:
                    seen_ctx[ctx] = CheckStatus(
                        context=ctx,
                        state=str(st.get("state") or "pending").lower(),
                        description=str(st.get("description") or "").strip(),
                        target_url=str(st.get("target_url") or "").strip(),
                    )
        except ProviderError:
            pass
        return list(seen_ctx.values())

    def get_remote_item_status(self, repo_slug: str, number: int) -> RemoteItemStatus:
        owner, repo = repo_slug.split("/", 1)
        issue = self._request("GET", f"/repos/{owner}/{repo}/issues/{number}") or {}
        if "pull_request" not in issue:
            return RemoteItemStatus(
                repo_slug=repo_slug,
                number=int(issue.get("number", number)),
                is_pr=False,
                state=str(issue.get("state") or "open").lower(),
                title=str(issue.get("title") or ""),
                html_url=str(issue.get("html_url") or ""),
            )

        pr = self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}") or {}
        head = pr.get("head") or {}
        head_sha = str(head.get("sha") or "")
        head_branch = str(head.get("ref") or "")
        merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
        state = "merged" if merged else str(pr.get("state") or "open").lower()
        mergeable = pr.get("mergeable") if isinstance(pr.get("mergeable"), bool) else None

        checks = self.list_commit_checks(repo_slug, head_sha) if (state == "open" and head_sha) else []

        reviews: list[ReviewSummary] = []
        if state == "open":
            try:
                raw_reviews = self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}/reviews")
                by_user: dict[str, str] = {}
                for rv in raw_reviews or []:
                    if not isinstance(rv, dict):
                        continue
                    r_state = str(rv.get("state") or "").upper()
                    if r_state not in ("APPROVED", "CHANGES_REQUESTED"):
                        continue
                    uname = str((rv.get("user") or {}).get("login") or "").strip()
                    if uname:
                        by_user[uname] = (
                            "REQUEST_CHANGES" if r_state == "CHANGES_REQUESTED" else r_state
                        )
                reviews = [ReviewSummary(reviewer=u, state=s) for u, s in by_user.items()]
            except ProviderError:
                pass

        return RemoteItemStatus(
            repo_slug=repo_slug,
            number=int(pr.get("number", number)),
            is_pr=True,
            state=state,
            title=str(pr.get("title") or ""),
            html_url=str(pr.get("html_url") or ""),
            head_sha=head_sha,
            head_branch=head_branch,
            mergeable=mergeable,
            draft=bool(pr.get("draft")),
            checks=tuple(checks),
            reviews=tuple(reviews),
        )
