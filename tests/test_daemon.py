"""End-to-end daemon tests covering cold-start, filtering, deep review, Draft PR, and controls."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from coding_bot.daemon import CodingBotDaemon
from coding_bot.models import AgentResult, Comment, IssueOrPR
from coding_bot.providers.base import ForgeProvider
from tests.helpers import make_test_config


class FakeProvider(ForgeProvider):
    def __init__(self) -> None:
        self.recent_comments: list[Comment] = []
        self.issues: dict[int, IssueOrPR] = {}
        self.threads: dict[int, list[Comment]] = {}
        self.posted: list[tuple[int, str, str]] = []  # (issue_num, cid, body)
        self.updated: list[tuple[str, str]] = []
        self.created_prs: list[tuple[str, str, str, str]] = []
        self._next_id = 500

    def check_auth(self) -> str:
        return "alice"

    def list_recent_comments(self, repo_slug: str, since_iso: str, limit: int = 50) -> list[Comment]:
        return list(self.recent_comments)

    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        return self.issues[number]

    def list_thread_comments(self, repo_slug: str, number: int, limit: int = 30) -> list[Comment]:
        return list(self.threads.get(number, []))

    def post_comment(self, repo_slug: str, number: int, body: str) -> str:
        self._next_id += 1
        cid = str(self._next_id)
        self.posted.append((number, cid, body))
        return cid

    def update_comment(
        self, repo_slug: str, comment_id: str, body: str, fallback_issue_number: int | None = None
    ) -> str:
        self.updated.append((comment_id, body))
        return comment_id

    def create_draft_pr(
        self, repo_slug: str, title: str, body: str, head: str, base: str
    ) -> tuple[int, str]:
        self.created_prs.append((title, body, head, base))
        return 99, f"https://git.example.com/gitea/{repo_slug}/pulls/99"

    def repo_clone_url(self, repo_slug: str) -> str:
        return f"https://git.example.com/gitea/{repo_slug}.git"


class FakeGitMgr:
    def __init__(self, work_root: Path) -> None:
        self.work_root = work_root
        self.repos_dir = work_root / "repos"
        self.worktrees_dir = work_root / "worktrees"
        self.dirty = False
        self.pushed: list[tuple[str, str]] = []

    def prepare_worktree(self, **kwargs) -> Path:
        wt = self.work_root / "worktrees" / kwargs["job_id"]
        wt.mkdir(parents=True, exist_ok=True)
        (wt / ".gitea").mkdir(exist_ok=True)
        (wt / ".gitea" / "PULL_REQUEST_TEMPLATE.md").write_text(
            "## 摘要\n## 验证\n", encoding="utf-8"
        )
        return wt

    def cleanup_worktree(self, repo_key: str, worktree_path: Path, **kwargs) -> None:
        return None

    def cleanup_extra_worktrees(self, extra_wt_root: Path, workspace_repos) -> None:
        return None

    def mirror_path(self, repo_key: str) -> Path:
        return self.repos_dir / f"{repo_key}.git"

    def delete_ref(self, repo_dir: Path, ref_name: str) -> bool:
        return False

    def prune_worktrees(self, repo_dir: Path) -> None:
        return None

    def get_diff(self, worktree_path: Path, base_ref: str, head_ref: str, max_bytes: int = 120_000) -> str:
        return "diff --git a/a.py b/a.py\n+print('hi')\n"

    def get_changed_files(self, worktree_path: Path, base_ref: str, head_ref: str) -> list[str]:
        return ["a.py"]

    def has_uncommitted_changes(self, worktree_path: Path) -> bool:
        return self.dirty

    def save_patch(self, worktree_path: Path, patch_path: Path) -> bool:
        if not self.dirty:
            return False
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        patch_path.write_text("diff --git a/a.py b/a.py\n+saved\n", encoding="utf-8")
        return True

    def detect_default_branch(self, repo_dir: Path, fallback: str = "main") -> str:
        return fallback

    def commit_and_push(self, **kwargs) -> str:
        from coding_bot.git_ops import GitOpsError, is_protected_branch

        if is_protected_branch(kwargs["branch"], kwargs["protected_patterns"]):
            raise GitOpsError(f"protected: {kwargs['branch']}")
        self.pushed.append((kwargs["branch"], kwargs["commit_message"]))
        return "abcdef1234567890"


class FakeRunner:
    def __init__(self, name: str, calls: list[tuple[str, str]], *, fail_mode: str = "") -> None:
        self.name = name
        self.calls = calls
        self.fail_mode = fail_mode
        self.resumed_sessions: list[str] = []

    def execute(
        self,
        *,
        job_id: str,
        worktree_path: Path,
        prompt: str,
        mode: str,
        model_id: str,
        effort: str,
        timeout_sec: int,
        cancel_event: threading.Event | None = None,
        extra_dirs: tuple[Path, ...] = (),
        skip_permissions: bool = False,
        idle_timeout_sec: int = 0,
        resume_session_id: str = "",
        on_progress=None,
    ) -> AgentResult:
        self.calls.append((job_id, mode))
        if resume_session_id:
            self.resumed_sessions.append(resume_session_id)
        if self.fail_mode and mode == self.fail_mode:
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=1,
                elapsed_sec=0.2,
                raw_log_path="/tmp/log",
                error_message="simulated failure",
                backend=self.name,
                model_id=model_id,
                effort=effort,
                session_id="sess-failed-1",
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
            )
        if mode == "review":
            payload = {
                "verdict": "approve",
                "summary": f"Reviewed by {self.name} ({job_id})",
                "findings": [
                    {
                        "severity": "optional",
                        "category": "quality",
                        "file": "a.py",
                        "lines": "1",
                        "confidence": 90,
                        "title": "Minor style",
                        "suggestion": "Keep clean",
                    }
                ],
                "test_gaps": [],
            }
            return AgentResult(
                success=True,
                text=json.dumps(payload),
                structured_json=payload,
                exit_code=0,
                elapsed_sec=0.1,
                raw_log_path="/tmp/log",
                backend=self.name,
                model_id=model_id,
                effort=effort,
            )
        if mode in ("dev", "fix"):
            payload = {
                "commit_message": "feat: add feature",
                "pr_title": "Add requested feature",
                "pr_body": "## 摘要\nImplemented.\n## 验证\n- unit test ok\n",
                "summary": "Done and tested.",
            }
            return AgentResult(
                success=True,
                text=json.dumps(payload),
                structured_json=payload,
                exit_code=0,
                elapsed_sec=0.1,
                raw_log_path="/tmp/log",
                backend=self.name,
                model_id=model_id,
                effort=effort,
            )
        return AgentResult(
            success=True,
            text="Answer text",
            structured_json=None,
            exit_code=0,
            elapsed_sec=0.1,
            raw_log_path="/tmp/log",
            backend=self.name,
            model_id=model_id,
            effort=effort,
        )


class DaemonTests(unittest.TestCase):
    def _build_daemon(self, tmp: Path):
        cfg = make_test_config(tmp)
        provider = FakeProvider()
        git_mgr = FakeGitMgr(tmp)
        runner_calls: list[tuple[str, str]] = []
        daemon = CodingBotDaemon(
            cfg,
            git_mgr=git_mgr,
            provider_factory=lambda _c, _t: provider,
            runner_factory=lambda name, _cfg, _wr: FakeRunner(name, runner_calls),
            token_resolver=lambda _c: "tok",
        )
        return daemon, provider, git_mgr, runner_calls

    def test_cold_start_ignores_history_then_processes_review_and_deep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daemon, provider, _, runner_calls = self._build_daemon(Path(tmp))
            try:
                provider.issues[7] = IssueOrPR(
                    number=7,
                    title="Test PR",
                    body="body",
                    author="alice",
                    is_pr=True,
                    state="open",
                    head_branch="feat-x",
                    head_sha="111122223333",
                    base_branch="main",
                    base_sha="aaaa11112222",
                )
                provider.recent_comments = [
                    Comment("1", "alice", "@coding-bot review", "2026-12-03T00:00:00Z", "", 7)
                ]
                # 1st poll initializes cursor only (no old comments replayed)
                self.assertEqual(daemon.poll_once(), 0)
                self.assertEqual(len(provider.posted), 0)

                # 2nd poll sees teammate (ignored), bot marker (ignored), and valid deep review
                provider.recent_comments = [
                    Comment("2", "teammate", "@coding-bot review", "2026-12-03T00:01:00Z", "", 7),
                    Comment("3", "alice", "@coding-bot review\n<!-- coding-bot -->", "2026-12-03T00:01:05Z", "", 7),
                    Comment("4", "alice", "@coding-bot agy neon high review deep", "2026-12-03T00:01:10Z", "", 7),
                ]
                self.assertEqual(daemon.poll_once(), 1)
                daemon.drain_queues()

                # 4 lens groups + 1 verifier = 5 runner calls
                self.assertEqual(len(runner_calls), 5)
                self.assertTrue(any(cid.endswith("-verifier") for cid, _ in runner_calls))
                self.assertEqual(len(provider.posted), 1)
                self.assertEqual(len(provider.updated), 1)
                self.assertIn("<!-- coding-bot -->", provider.updated[0][1])
                self.assertIn("review (deep)", provider.updated[0][1])
            finally:
                daemon.stop()

    def test_dev_on_issue_creates_draft_pr_and_colleague_pr_fix_branches_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daemon, provider, git_mgr, _ = self._build_daemon(Path(tmp))
            try:
                # Cold start
                self.assertEqual(daemon.poll_once(), 0)

                provider.issues[10] = IssueOrPR(
                    number=10,
                    title="Need new feature",
                    body="desc",
                    author="alice",
                    is_pr=False,
                    state="open",
                    base_branch="main",
                )
                provider.issues[11] = IssueOrPR(
                    number=11,
                    title="Colleague PR",
                    body="desc",
                    author="colleague",
                    is_pr=True,
                    state="open",
                    head_branch="colleague-branch",
                    head_sha="999988887777",
                    base_branch="main",
                    base_sha="aaaa11112222",
                )
                git_mgr.dirty = True
                provider.recent_comments = [
                    Comment("20", "alice", "@coding-bot dev 实现一下", "2026-12-03T00:02:00Z", "", 10),
                    Comment("21", "alice", "@coding-bot fix 修下空指针", "2026-12-03T00:02:05Z", "", 11),
                    Comment("22", "alice", "@coding-bot help", "2026-12-03T00:02:10Z", "", 10),
                    Comment("23", "alice", "@coding-bot status", "2026-12-03T00:02:15Z", "", 10),
                ]
                enqueued = daemon.poll_once()
                self.assertEqual(enqueued, 2)  # dev + fix queued; help + status immediate
                daemon.drain_queues()

                pushed_branches = [b for b, _ in git_mgr.pushed]
                self.assertTrue(any(b.startswith("coding-bot/dev-issue-10-") for b in pushed_branches))
                self.assertTrue(any(b.startswith("coding-bot/fix-pr-11-") for b in pushed_branches))
                self.assertNotIn("colleague-branch", pushed_branches)
                self.assertEqual(len(provider.created_prs), 2)
                self.assertEqual(provider.created_prs[0][3], "main")
                self.assertEqual(provider.created_prs[1][3], "colleague-branch")
            finally:
                daemon.stop()

    def test_standard_review_cancel_and_protected_branch_refusal(self) -> None:
        from coding_bot.git_ops import GitOpsError, GitWorkspaceManager

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            daemon, provider, _, runner_calls = self._build_daemon(tmp_path)
            try:
                # Cold start
                self.assertEqual(daemon.poll_once(), 0)
                provider.issues[8] = IssueOrPR(
                    number=8,
                    title="Standard Review PR",
                    body="body",
                    author="alice",
                    is_pr=True,
                    state="open",
                    head_branch="feat-std",
                    head_sha="111122223333",
                    base_branch="main",
                    base_sha="aaaa11112222",
                )
                provider.recent_comments = [
                    Comment("30", "alice", "@coding-bot review", "2026-12-03T00:03:00Z", "", 8),
                    Comment("31", "alice", "@coding-bot cancel", "2026-12-03T00:03:01Z", "", 8),
                ]
                enqueued = daemon.poll_once()
                self.assertEqual(enqueued, 1)
                daemon.drain_queues()

                # Cancel signal sent immediately during poll_once; task marked cancelled or finished cleanly.
                tasks = daemon.store.get_recent_tasks("gitea:acme/demo-repo")
                self.assertTrue(any(t.status == "cancelled" for t in tasks))
                self.assertTrue(any("Cancel" in body for _, _, body in provider.posted))

                # Protected branch check raises GitOpsError before committing/pushing.
                with self.assertRaises(GitOpsError):
                    GitWorkspaceManager.commit_and_push(
                        worktree_path=tmp_path,
                        branch="release/2026.12",
                        commit_message="bad push",
                        token="tok",
                        protected_patterns=("main", "release/*"),
                    )
            finally:
                daemon.stop()

    def test_patch_saved_on_write_failure_resume_usage_and_daily_cap(self) -> None:
        from dataclasses import replace
        from coding_bot.quota import QuotaBucket, QuotaReport

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base_cfg = make_test_config(tmp_path)
            cfg = replace(
                base_cfg,
                general=replace(base_cfg.general, max_daily_jobs=2),
            )
            provider = FakeProvider()
            git_mgr = FakeGitMgr(tmp_path)
            git_mgr.dirty = True
            runner_calls: list[tuple[str, str]] = []
            runners_created: dict[str, FakeRunner] = {}

            def _make_runner(name, _cfg, _wr):
                r = FakeRunner(name, runner_calls, fail_mode="dev")
                runners_created[name] = r
                return r

            fake_report = QuotaReport(
                buckets=(
                    QuotaBucket("Gemini Models", "gemini-weekly", "Weekly", "weekly", 0.55, "2026-12-08T00:00:00Z"),
                )
            )
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=git_mgr,
                provider_factory=lambda _c, _t: provider,
                runner_factory=_make_runner,
                token_resolver=lambda _c: "tok",
                quota_fetcher=lambda _bin: fake_report,
            )
            try:
                self.assertEqual(daemon.poll_once(), 0)
                provider.issues[50] = IssueOrPR(
                    number=50,
                    title="Long Feature",
                    body="desc",
                    author="alice",
                    is_pr=False,
                    state="open",
                    base_branch="main",
                )
                # 1) dev fails -> patch saved + session_id recorded + usage control works
                provider.recent_comments = [
                    Comment("100", "alice", "@coding-bot dev 实现大功能", "2026-12-03T00:05:00Z", "", 50),
                    Comment("101", "alice", "@coding-bot usage", "2026-12-03T00:05:01Z", "", 50),
                ]
                self.assertEqual(daemon.poll_once(), 1)
                daemon.drain_queues()

                tasks = daemon.store.get_recent_tasks("gitea:acme/demo-repo")
                failed_task = tasks[0]
                self.assertEqual(failed_task.status, "failed")
                self.assertEqual(failed_task.session_id, "sess-failed-1")
                self.assertIsNotNone(failed_task.patch_path)
                self.assertTrue(Path(failed_task.patch_path).is_file())
                self.assertTrue(any("Gemini Models" in body for _, _, body in provider.posted))

                # 2) resume previous failed task -> passes resume_session_id
                runners_created["agy"].fail_mode = ""
                provider.recent_comments = [
                    Comment(
                        "102",
                        "alice",
                        f"@coding-bot resume {failed_task.job_id} 继续完成",
                        "2026-12-03T00:06:00Z",
                        "",
                        50,
                    ),
                ]
                self.assertEqual(daemon.poll_once(), 1)
                daemon.drain_queues()
                self.assertEqual(runners_created["agy"].resumed_sessions, ["sess-failed-1"])

                # 3) daily job cap (2) now reached -> 3rd AI command blocked by circuit breaker
                provider.recent_comments = [
                    Comment("103", "alice", "@coding-bot 问个问题", "2026-12-03T00:07:00Z", "", 50),
                ]
                self.assertEqual(daemon.poll_once(), 0)
                self.assertTrue(any("配额熔断" in body for _, _, body in provider.posted))
            finally:
                daemon.stop()

    def test_unconfigured_sibling_changes_saved_as_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "work"
            ws_root = Path(tmp) / "ws"
            sib_repo = ws_root / "sibling-app"
            (sib_repo / ".git").mkdir(parents=True)

            cfg = make_test_config(work_root)
            from dataclasses import replace

            cfg = replace(cfg, general=replace(cfg.general, workspace_roots=(ws_root,)))
            provider = FakeProvider()
            provider.issues[101] = IssueOrPR(
                number=101,
                title="Rate limit issue",
                body="desc",
                state="open",
                author="alice",
                is_pr=False,
                base_branch="main",
            )
            git_mgr = FakeGitMgr(work_root)
            git_mgr.dirty = True

            class SiblingEditingRunner(FakeRunner):
                def execute(self, *, job_id, worktree_path, extra_dirs=(), **kwargs):
                    for d in extra_dirs:
                        if str(d).endswith("__extra"):
                            (Path(d) / "sibling-app").mkdir(parents=True, exist_ok=True)
                    return super().execute(
                        job_id=job_id, worktree_path=worktree_path, extra_dirs=extra_dirs, **kwargs
                    )

            daemon = CodingBotDaemon(
                cfg,
                git_mgr=git_mgr,
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _cfg, _wr: SiblingEditingRunner(name, []),
                token_resolver=lambda _c: "tok",
            )
            try:
                daemon.store.set_cursor("gitea:acme/demo-repo", "2026-12-03T00:00:00Z")
                provider.recent_comments = [
                    Comment("200", "alice", "@coding-bot fix 跨仓修复", "2026-12-03T00:05:00Z", "", 101),
                ]
                self.assertEqual(daemon.poll_once(), 1)
                daemon.drain_queues()

                patches = list((work_root / "patches").glob("*-sibling-app.patch"))
                self.assertEqual(len(patches), 1)
                self.assertTrue(patches[0].is_file())
                final_comment = provider.updated[-1][1]
                self.assertIn("git apply", final_comment)
                self.assertIn("sibling-app.patch", final_comment)
            finally:
                daemon.stop()

    def test_post_push_hook_phase2_agent_task_and_auto_comment(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "work"
            marker_file = Path(tmp) / "hook-env.txt"
            cfg = make_test_config(work_root)
            repo0 = replace(
                cfg.repos[0],
                post_push_cmd=(
                    f'printf "%s|%s|%s" "$CODING_BOT_HEAD_SHA" "$CODING_BOT_PR_NUMBER" "$CODING_BOT_BRANCH" '
                    f'> "{marker_file}" && echo hook-done'
                ),
                post_push_comment="/ci build",
            )
            cfg = replace(cfg, repos=(repo0,))

            provider = FakeProvider()
            provider.issues[88] = IssueOrPR(
                number=88,
                title="Fix flaky test",
                body="desc",
                state="open",
                author="alice",
                is_pr=True,
                head_branch="feat/my-pr",
                base_branch="main",
                html_url="https://git.example.com/gitea/acme/demo-repo/pulls/88",
            )
            git_mgr = FakeGitMgr(work_root)
            git_mgr.dirty = True
            prompts_seen: list[str] = []

            class TwoPhaseRunner:
                def execute(self, *, job_id, worktree_path, prompt, **kwargs):
                    prompts_seen.append(prompt)
                    if job_id.endswith("-postpush"):
                        return AgentResult(
                            success=True,
                            text="已上传 local evidence 并更新 PR 描述。",
                            structured_json=None,
                            exit_code=0,
                            elapsed_sec=0.2,
                            raw_log_path=work_root / "p2.log",
                            session_id="sess-p2",
                            input_tokens=10,
                            output_tokens=20,
                            total_tokens=30,
                        )
                    payload = {
                        "commit_message": "fix: add deterministic regression test",
                        "pr_title": "fix: flaky test",
                        "pr_body": "## Summary\nFixed",
                        "summary": "Added subprocess regression test.",
                        "post_push_task": "Generate and upload local review evidence for pushed HEAD",
                    }
                    return AgentResult(
                        success=True,
                        text=f"```json\n{json.dumps(payload)}\n```",
                        structured_json=payload,
                        exit_code=0,
                        elapsed_sec=0.3,
                        raw_log_path=work_root / "p1.log",
                        session_id="sess-p1",
                        input_tokens=100,
                        output_tokens=50,
                        total_tokens=150,
                    )

            daemon = CodingBotDaemon(
                cfg,
                git_mgr=git_mgr,
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _cfg, _wr: TwoPhaseRunner(),
                token_resolver=lambda _c: "tok",
            )
            try:
                daemon.store.set_cursor("gitea:acme/demo-repo", "2026-12-03T00:00:00Z")
                provider.recent_comments = [
                    Comment(
                        "300",
                        "alice",
                        "@coding-bot fix it and upload evidence + /ci build",
                        "2026-12-03T00:05:00Z",
                        "",
                        88,
                    ),
                ]
                self.assertEqual(daemon.poll_once(), 1)
                daemon.drain_queues()

                # 1) post_push_cmd ran with pushed SHA, PR#, and branch
                self.assertTrue(marker_file.is_file())
                self.assertEqual(
                    marker_file.read_text(encoding="utf-8"),
                    "abcdef1234567890|88|feat/my-pr",
                )
                # 2) Phase-2 post_push_task ran with pushed HEAD SHA and PR #88
                self.assertEqual(len(prompts_seen), 2)
                self.assertIn("abcdef1234567890", prompts_seen[1])
                self.assertIn("PR #88", prompts_seen[1])
                self.assertIn("Generate and upload local review evidence", prompts_seen[1])
                # 3) post_push_comment posted `/ci build` to PR #88
                self.assertTrue(
                    any(num == 88 and body == "/ci build" for num, _, body in provider.posted)
                )
                # 4) Final comment & task record include both phases
                final_comment = provider.updated[-1][1]
                self.assertIn("Post-Push Hook", final_comment)
                self.assertIn("Post-Push Task", final_comment)
                self.assertIn("Post-Push 执行结果", final_comment)
                self.assertIn("已上传 local evidence", final_comment)
                self.assertIn("Post-Push Comment", final_comment)

                task = daemon.store.get_recent_tasks("gitea:acme/demo-repo", limit=1)[0]
                self.assertEqual(task.status, "succeeded")
                self.assertEqual(task.session_id, "sess-p1,sess-p2")
                self.assertEqual(task.total_tokens, 180)
            finally:
                daemon.stop()

    def test_rate_limit_429_global_cooldown_auto_resume_and_non_retryable_fail_fast(self) -> None:
        from coding_bot.daemon import BackendRateLimitGovernor

        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "work"
            cfg = make_test_config(work_root)
            provider = FakeProvider()
            provider.issues[201] = IssueOrPR(
                number=201,
                title="Test 429 retry",
                body="desc",
                state="open",
                author="alice",
                is_pr=False,
                base_branch="main",
            )
            provider.issues[202] = IssueOrPR(
                number=202,
                title="Test auth fail-fast",
                body="desc",
                state="open",
                author="alice",
                is_pr=False,
                base_branch="main",
            )
            git_mgr = FakeGitMgr(work_root)
            attempts: list[dict] = []

            class Flaky429Runner:
                name = "agy"
                supports_resume = True

                def execute(self, *, job_id, worktree_path, prompt, resume_session_id="", **kwargs):
                    attempts.append({"job_id": job_id, "resume": resume_session_id, "prompt": prompt})
                    if "auth-fail" in prompt:
                        return AgentResult(
                            success=False,
                            text="",
                            structured_json=None,
                            exit_code=1,
                            elapsed_sec=0.05,
                            raw_log_path=str(work_root / "auth.log"),
                            error_message="CLI exited with code 1: 401 Unauthorized not logged in",
                            error_category="auth",
                        )
                    # First attempt hits 429 after producing session_id; retry resumes cleanly
                    if not resume_session_id:
                        return AgentResult(
                            success=False,
                            text="",
                            structured_json=None,
                            exit_code=1,
                            elapsed_sec=0.1,
                            raw_log_path=str(work_root / "rl1.log"),
                            error_message="HTTP 429 RESOURCE_EXHAUSTED",
                            session_id="sess-429-1",
                            input_tokens=40,
                            output_tokens=10,
                            total_tokens=50,
                            error_category="rate_limit",
                            retry_after_sec=0.05,
                        )
                    return AgentResult(
                        success=True,
                        text="Recovered after 429 cooldown!",
                        structured_json=None,
                        exit_code=0,
                        elapsed_sec=0.2,
                        raw_log_path=str(work_root / "rl2.log"),
                        session_id=resume_session_id,
                        input_tokens=60,
                        output_tokens=20,
                        total_tokens=80,
                    )

            gov = BackendRateLimitGovernor(
                base_cooldown_sec=0.05,
                max_cooldown_sec=0.2,
                burst_dedupe_sec=0.5,
            )
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=git_mgr,
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _cfg, _wr: Flaky429Runner(),
                token_resolver=lambda _c: "tok",
                rate_limit_governor=gov,
                transient_retry_base_sec=0.05,
            )
            try:
                daemon.store.set_cursor("gitea:acme/demo-repo", "2026-12-03T00:00:00Z")
                provider.recent_comments = [
                    Comment("401", "alice", "@coding-bot ask normal question", "2026-12-03T00:05:00Z", "", 201),
                    Comment("402", "alice", "@coding-bot ask auth-fail case", "2026-12-03T00:05:01Z", "", 202),
                ]
                self.assertEqual(daemon.poll_once(), 2)
                daemon.drain_queues()

                # Job 201 succeeded via automatic --resume after 429 cooldown with combined tokens (50 + 80 = 130)
                t201 = [t for t in daemon.store.get_recent_tasks("gitea:acme/demo-repo", limit=10) if t.issue_number == 201][0]
                self.assertEqual(t201.status, "succeeded")
                self.assertEqual(t201.session_id, "sess-429-1")
                self.assertEqual(t201.total_tokens, 130)
                resumed = [a for a in attempts if a["resume"] == "sess-429-1"]
                self.assertEqual(len(resumed), 1)

                # Job 202 (auth error) failed fast in 1 attempt with zero retries
                t202 = [t for t in daemon.store.get_recent_tasks("gitea:acme/demo-repo", limit=10) if t.issue_number == 202][0]
                self.assertEqual(t202.status, "failed")
                auth_attempts = [a for a in attempts if "auth-fail" in a["prompt"]]
                self.assertEqual(len(auth_attempts), 1)
            finally:
                daemon.stop()


if __name__ == "__main__":
    unittest.main()
