"""Gitea REST API v1 provider compatible with older Gitea versions and subpath URLs."""

from __future__ import annotations

import json
import re
import subprocess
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
    IssueOrPR,
    PullReview,
    RemoteItemStatus,
    ReviewInlineComment,
    ReviewSummary,
)
from coding_bot.providers.base import ForgeProvider, ProviderError

_ISSUE_NUM_RE = re.compile(r"/(?:issues|pulls)/(\d+)$")
_HTTP_STATUS_RE = re.compile(r"^HTTP/\S+\s+(\d{3})\b", re.MULTILINE)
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


def _is_transient_provider_error(exc: ProviderError) -> bool:
    if exc.status_code in (429, 502, 503, 504):
        return True
    if exc.status_code is not None and 400 <= exc.status_code < 500:
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


class GiteaProvider(ForgeProvider):
    """REST v1 client for self-hosted Gitea instances (including subpaths like /gitea)."""

    def __init__(self, cfg: ProviderConfig, token: str, timeout_sec: int = 20) -> None:
        self.cfg = cfg
        self.token = token
        self.timeout_sec = timeout_sec
        self.base_url = cfg.base_url.rstrip("/")

    def _build_url(self, endpoint: str, query: dict[str, Any] | None = None) -> str:
        clean = endpoint.lstrip("/")
        url = f"{self.base_url}/api/v1/{clean}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url

    def _request_via_tea(
        self,
        method: str,
        endpoint: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        path = "/" + endpoint.lstrip("/")
        if query:
            path = f"{path}?{urllib.parse.urlencode(query)}"

        cmd = [
            self.cfg.tea_bin,
            "api",
            "--login",
            self.cfg.tea_login,
            "--include",
            "-X",
            method,
        ]
        stdin_data: str | None = None
        if payload is not None:
            cmd.extend(["-d", "@-"])
            stdin_data = json.dumps(payload)
        cmd.append(path)

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_data,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ProviderError(
                f"Gitea tea CLI '{self.cfg.tea_bin}' not found in PATH"
            ) from exc
        except subprocess.SubprocessError as exc:
            raise ProviderError(f"Gitea tea api {method} {endpoint} failed: {exc}") from exc

        status_matches = _HTTP_STATUS_RE.findall(proc.stderr or "")
        status_code = int(status_matches[-1]) if status_matches else None

        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()[:300]
            raise ProviderError(
                f"Gitea tea api {method} {endpoint} failed (exit {proc.returncode}): {err_msg}",
                status_code=status_code,
            )
        if status_code is not None and status_code >= 400:
            body_text = (proc.stdout or proc.stderr or "").strip()[:300]
            raise ProviderError(
                f"Gitea tea api {method} {endpoint} failed ({status_code}): {body_text}",
                status_code=status_code,
            )

        raw = proc.stdout or ""
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"Gitea tea api {method} {endpoint} returned invalid JSON: {raw.strip()[:200]}"
            ) from exc

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        retryable_method = method.upper() in ("GET", "PATCH", "PUT", "DELETE")
        max_attempts = 3 if retryable_method else 1
        last_exc: ProviderError | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return self._request_once(method, endpoint, query=query, payload=payload)
            except ProviderError as exc:
                last_exc = exc
                if attempt < max_attempts and _is_transient_provider_error(exc):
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
        if self.cfg.tea_login:
            return self._request_via_tea(method, endpoint, query=query, payload=payload)

        url = self._build_url(endpoint, query=query)
        data: bytes | None = None
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/json",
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
            raise ProviderError(
                f"Gitea API {method} {endpoint} failed ({exc.code}): {body_text[:300]}",
                status_code=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"Gitea API {method} {endpoint} network error: {exc.reason}") from exc

    @staticmethod
    def _extract_issue_number(item: dict[str, Any]) -> int | None:
        for key in ("issue_url", "pull_request_url", "html_url"):
            val = str(item.get(key) or "")
            # html_url often has #issuecomment-123 at the end
            base_part = val.split("#", 1)[0]
            m = _ISSUE_NUM_RE.search(base_part)
            if m:
                return int(m.group(1))
        return None

    def _parse_comment(self, item: dict[str, Any], fallback_issue_num: int = 0) -> Comment | None:
        issue_num = self._extract_issue_number(item) or fallback_issue_num
        if issue_num <= 0:
            return None
        user = item.get("user") or {}
        return Comment(
            id=str(item.get("id", "")),
            author=str(user.get("login") or user.get("username") or ""),
            body=str(item.get("body") or ""),
            created_at=str(item.get("created_at") or ""),
            updated_at=str(item.get("updated_at") or ""),
            issue_number=issue_num,
            html_url=str(item.get("html_url") or ""),
            is_pr_hint=bool(item.get("pull_request_url")),
        )

    def check_auth(self) -> str:
        data = self._request("GET", "/user")
        return str((data or {}).get("login") or (data or {}).get("username") or "")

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
        page_size = max(1, min(limit, 50))
        max_pages = 20
        seen_ids: set[str] = set()
        comments: list[Comment] = []

        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"since": since_iso, "limit": page_size}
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
            if len(batch) < page_size:
                break

        comments.sort(key=self._sort_key)
        return comments

    @staticmethod
    def _extract_usernames(users_obj: Any, fallback_single: Any = None) -> tuple[str, ...]:
        names: list[str] = []
        seen: set[str] = set()
        raw_list = users_obj if isinstance(users_obj, list) else []
        candidates = list(raw_list)
        if isinstance(fallback_single, dict):
            candidates.append(fallback_single)
        for u in candidates:
            if not isinstance(u, dict):
                continue
            uname = str(u.get("login") or u.get("username") or "").strip()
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
        title = str(pr.get("title") or "")
        raw_state = str(pr.get("state") or "open").strip().lower()
        is_merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
        pr_state = "merged" if (raw_state == "closed" and is_merged) else (raw_state or "open")
        return IssueOrPR(
            number=int(pr.get("number", fallback_num)),
            title=title,
            body=str(pr.get("body") or ""),
            author=str(user.get("login") or user.get("username") or ""),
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
            draft=bool(pr.get("draft")) or title.lower().startswith(("wip:", "draft:")),
            updated_at=str(pr.get("updated_at") or ""),
        )

    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        owner, repo = repo_slug.split("/", 1)
        try:
            pr = self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}")
            if isinstance(pr, dict):
                return self._parse_pr(repo_slug, pr, fallback_num=number)
        except ProviderError as exc:
            if exc.status_code != 404:
                raise

        issue = self._request("GET", f"/repos/{owner}/{repo}/issues/{number}")
        repo_info = self._request("GET", f"/repos/{owner}/{repo}")
        default_branch = str((repo_info or {}).get("default_branch") or "main")
        clone_url = str((repo_info or {}).get("clone_url") or self.repo_clone_url(repo_slug))
        user = issue.get("user") or {}
        return IssueOrPR(
            number=int(issue.get("number", number)),
            title=str(issue.get("title") or ""),
            body=str(issue.get("body") or ""),
            author=str(user.get("login") or user.get("username") or ""),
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
            query={"limit": limit},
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
        prefix = self.cfg.draft_title_prefix
        final_title = title
        if prefix and not title.lower().startswith(prefix.strip().lower()):
            final_title = f"{prefix}{title}"
        res = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            payload={
                "title": final_title,
                "body": body,
                "head": head,
                "base": base,
            },
        )
        return int(res["number"]), str(res.get("html_url") or "")

    def repo_clone_url(self, repo_slug: str) -> str:
        return f"{self.base_url}/{repo_slug}.git"

    def list_open_prs(self, repo_slug: str, limit: int = 50) -> list[IssueOrPR]:
        owner, repo = repo_slug.split("/", 1)
        page_size = max(1, min(limit, 50))
        max_pages = 4
        seen_nums: set[int] = set()
        prs: list[IssueOrPR] = []
        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"state": "open", "limit": page_size}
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
            if len(batch) < page_size:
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
            user = rv.get("user") or {}
            author = str(user.get("login") or user.get("username") or "").strip()
            raw_cnt = rv.get("comments_count")
            comments_count = int(raw_cnt) if isinstance(raw_cnt, int) else None
            reviews.append(
                PullReview(
                    id=rid,
                    author=author,
                    state=norm_state,
                    body=str(rv.get("body") or "").strip(),
                    submitted_at=str(rv.get("submitted_at") or ""),
                    commit_id=str(rv.get("commit_id") or ""),
                    dismissed=bool(rv.get("dismissed")),
                    comments_count=comments_count,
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
            cid = str(item.get("id") or "").strip()
            body = str(item.get("body") or "").strip()
            if not body:
                continue
            line: int | None = None
            for lk in ("new_line_num", "old_line_num", "line", "position"):
                lv = item.get(lk)
                if isinstance(lv, int) and lv > 0:
                    line = lv
                    break
            user = item.get("user") or {}
            author = str(user.get("login") or user.get("username") or "").strip()
            comments.append(
                ReviewInlineComment(
                    id=cid,
                    path=str(item.get("path") or "").strip(),
                    line=line,
                    body=body,
                    author=author,
                    html_url=str(item.get("html_url") or ""),
                )
            )
        return comments

    def list_commit_checks(self, repo_slug: str, commit_sha: str) -> list[CheckStatus]:
        if not commit_sha:
            return []
        owner, repo = repo_slug.split("/", 1)
        combined = self._request(
            "GET", f"/repos/{owner}/{repo}/commits/{commit_sha}/status"
        )
        raw_statuses = (
            combined.get("statuses") if isinstance(combined, dict) else None
        ) or []
        seen_ctx: dict[str, CheckStatus] = {}
        for st in raw_statuses:
            if not isinstance(st, dict):
                continue
            ctx = str(st.get("context") or st.get("name") or "").strip()
            if not ctx:
                continue
            if ctx not in seen_ctx:
                seen_ctx[ctx] = CheckStatus(
                    context=ctx,
                    state=str(st.get("status") or st.get("state") or "pending").lower(),
                    description=str(st.get("description") or "").strip(),
                    target_url=str(st.get("target_url") or "").strip(),
                )
        return list(seen_ctx.values())

    def get_remote_item_status(self, repo_slug: str, number: int) -> RemoteItemStatus:
        owner, repo = repo_slug.split("/", 1)
        try:
            pr = self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}")
            if isinstance(pr, dict):
                head = pr.get("head") or {}
                head_sha = str(head.get("sha") or "")
                head_branch = str(head.get("ref") or "")
                merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
                raw_state = str(pr.get("state") or "open").lower()
                state = "merged" if merged else raw_state
                title = str(pr.get("title") or "")
                draft = bool(pr.get("draft")) or title.lower().startswith(("wip:", "draft:"))
                mergeable = pr.get("mergeable") if isinstance(pr.get("mergeable"), bool) else None

                checks: list[CheckStatus] = []
                if state == "open" and head_sha:
                    try:
                        checks = self.list_commit_checks(repo_slug, head_sha)
                    except ProviderError:
                        pass

                reviews: list[ReviewSummary] = []
                if state == "open":
                    try:
                        raw_reviews = self._request(
                            "GET", f"/repos/{owner}/{repo}/pulls/{number}/reviews"
                        )
                        by_user: dict[str, str] = {}
                        for rv in raw_reviews or []:
                            if not isinstance(rv, dict) or rv.get("dismissed"):
                                continue
                            r_state = str(rv.get("state") or "").upper()
                            if r_state not in ("APPROVED", "REQUEST_CHANGES"):
                                continue
                            user = rv.get("user") or {}
                            uname = str(user.get("login") or user.get("username") or "").strip()
                            if uname:
                                by_user[uname] = r_state
                        reviews = [ReviewSummary(reviewer=u, state=s) for u, s in by_user.items()]
                    except ProviderError:
                        pass

                return RemoteItemStatus(
                    repo_slug=repo_slug,
                    number=int(pr.get("number", number)),
                    is_pr=True,
                    state=state,
                    title=title,
                    html_url=str(pr.get("html_url") or ""),
                    head_sha=head_sha,
                    head_branch=head_branch,
                    mergeable=mergeable,
                    draft=draft,
                    checks=tuple(checks),
                    reviews=tuple(reviews),
                )
        except ProviderError as exc:
            if exc.status_code != 404:
                raise

        issue = self._request("GET", f"/repos/{owner}/{repo}/issues/{number}") or {}
        return RemoteItemStatus(
            repo_slug=repo_slug,
            number=int(issue.get("number", number)),
            is_pr=False,
            state=str(issue.get("state") or "open").lower(),
            title=str(issue.get("title") or ""),
            html_url=str(issue.get("html_url") or ""),
        )
