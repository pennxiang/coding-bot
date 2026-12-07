"""Tests for decoupled PR/branch session tracking, Local-First sync, adapters, and safe attach."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_bot.channels import InboundMessage
from coding_bot.config import InboxConfig
from coding_bot.daemon import CodingBotDaemon
from coding_bot.inbox import InboxWatcher
from coding_bot.models import CheckStatus, ForgeEvent, IssueOrPR
from coding_bot.notifier import Notifier, ProgressSnapshot
from coding_bot.sessions import (
    DetectionContext,
    HookConfig,
    PushRecord,
    SessionAdapter,
    SessionLedger,
    SessionSyncService,
    SessionTransport,
    TrackedBranch,
    TransportError,
    build_attach_plan,
    install_global_pre_push_hook,
    load_hook_config,
    parse_repo_slug_from_remote,
    prepare_safe_worktree,
    register_session_adapter,
    registered_session_adapters,
    save_hook_config,
    unregister_session_adapter,
    verify_bidirectional_ssh,
)
from coding_bot.sessions.adapters.agy import AgyCliAdapter
from coding_bot.sessions.adapters.claude import (
    ClaudeCliAdapter,
    ClaudeIdeAdapter,
    encode_claude_project_dir,
)
from coding_bot.sessions.adapters.codex import CodexCliAdapter
from coding_bot.sessions.adapters.generic import GenericSessionAdapter
from coding_bot.sessions.models import BranchSession, DetectedSession
from coding_bot.store import StateStore
from tests.helpers import make_test_config
from tests.test_daemon import FakeGitMgr, FakeProvider, FakeRunner


class _FlakyTransport(SessionTransport):
    """In-memory central transport whose online/offline state can be toggled."""

    def __init__(self, central_db: Path) -> None:
        self.central_db = central_db
        self.online = True

    def ping(self) -> tuple[bool, str]:
        return (True, "ok") if self.online else (False, "offline")

    def ingest_batch(self, records: list[PushRecord]) -> int:
        if not self.online:
            raise TransportError("central host unreachable")
        ledger = SessionLedger(self.central_db)
        try:
            for r in records:
                ledger.record_push(r, mark_synced=True, is_sync_replay=True)
            return len(records)
        finally:
            ledger.close()

    def query_branches(
        self,
        *,
        target: str = "",
        repo_slug: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
    ) -> list[TrackedBranch]:
        if not self.online:
            raise TransportError("central host unreachable")
        ledger = SessionLedger(self.central_db)
        try:
            if target:
                found = ledger.find_branch(target)
                return [found] if found is not None else []
            return ledger.list_branches(
                repo_slug=repo_slug,
                host_id=host_id,
                pr_only=pr_only,
                open_only=open_only,
                limit=limit,
            )
        finally:
            ledger.close()


class _RecordingNotifier(Notifier):
    def __init__(self) -> None:
        self.events: list[ForgeEvent] = []

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_finished(self, snap: ProgressSnapshot, **kwargs) -> None:
        return None

    def on_quota_warning(self, message: str) -> None:
        return None

    def on_forge_event(self, event: ForgeEvent) -> None:
        self.events.append(event)


class SessionLedgerAndSyncTests(unittest.TestCase):
    def test_remote_url_slug_parsing(self) -> None:
        self.assertEqual(
            parse_repo_slug_from_remote("git@github.com:acme/demo-repo.git"),
            "acme/demo-repo",
        )
        self.assertEqual(
            parse_repo_slug_from_remote("https://git.example.com/gitea/org/app.git"),
            "org/app",
        )
        self.assertEqual(
            parse_repo_slug_from_remote("ssh://git@git.example.com:2222/team/service"),
            "team/service",
        )

    def test_unique_branch_pr_ledger_with_multi_agent_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SessionLedger(Path(tmp) / "state.db")
            try:
                # Push 1 from laptop via claude-cli
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/login",
                        head_sha="aaa111",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-claude-1",
                        session_name="Implement OAuth login",
                        cwd="/work/demo-repo",
                        resumable=True,
                        pushed_at="2026-12-06T01:00:00Z",
                    ),
                    mark_synced=True,
                )
                # Repeat push from same session increments push_count, keeps created_at
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/login",
                        head_sha="aaa222",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-claude-1",
                        session_name="Implement OAuth login",
                        cwd="/work/demo-repo",
                        resumable=True,
                        pushed_at="2026-12-06T01:10:00Z",
                    ),
                    mark_synced=True,
                )
                # Later fix on bot-server via agy-cli creates second 1:N session on same branch
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/login",
                        head_sha="bbb333",
                        host_id="bot-server",
                        ssh_target="bot-server",
                        client_id="agy-cli",
                        session_id="sess-agy-2",
                        session_name="Fix CI timeout",
                        cwd="/srv/demo-repo",
                        resumable=True,
                        pushed_at="2026-12-06T02:00:00Z",
                    ),
                    mark_synced=True,
                )
                # Also test 1-session-to-N-PR sharing
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/logout",
                        head_sha="ccc444",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-claude-1",
                        session_name="Implement OAuth login",
                        cwd="/work/demo-repo",
                        resumable=True,
                        pushed_at="2026-12-06T02:15:00Z",
                    ),
                    mark_synced=True,
                )

                bound = ledger.bind_pr(
                    "acme/demo-repo",
                    "feat/login",
                    42,
                    pr_title="Add OAuth login",
                    pr_url="https://git.example.com/acme/demo-repo/pulls/42",
                    pr_state="open",
                )
                self.assertTrue(bound)

                item = ledger.find_branch("demo-repo#42")
                self.assertIsNotNone(item)
                assert item is not None
                self.assertEqual(item.created_at, "2026-12-06T01:00:00Z")
                self.assertEqual(len(item.sessions), 2)
                # Latest session is the newer agy-cli session
                self.assertEqual(item.latest_session.client_id, "agy-cli")  # type: ignore[union-attr]
                self.assertEqual(item.latest_session.session_id, "sess-agy-2")  # type: ignore[union-attr]
                claude_sess = [s for s in item.sessions if s.client_id == "claude-cli"][0]
                self.assertEqual(claude_sess.push_count, 2)
                self.assertEqual(claude_sess.created_at, "2026-12-06T01:00:00Z")
                self.assertEqual(claude_sess.updated_at, "2026-12-06T01:10:00Z")

                # Flexible target lookups
                self.assertEqual(
                    ledger.find_branch("https://git.example.com/acme/demo-repo/pulls/42").pr_number,  # type: ignore[union-attr]
                    42,
                )
                self.assertEqual(ledger.find_branch("#42").branch, "feat/login")  # type: ignore[union-attr]

                # Shared session detection across 2 branches
                shared = ledger.find_branches_sharing_session("dev-laptop", "claude-cli", "sess-claude-1")
                self.assertEqual({b.branch for b in shared}, {"feat/login", "feat/logout"})
            finally:
                ledger.close()

    def test_local_first_backup_offline_fallback_and_idempotent_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_db = tmp_path / "local-sessions.db"
            central_db = tmp_path / "central-state.db"
            cfg = HookConfig(
                host_id="dev-laptop",
                ssh_target="dev-laptop",
                report_mode="ssh",
                local_db_path=local_db,
                central_db_path=central_db,
                bot_ssh_target="bot-server",
            )
            transport = _FlakyTransport(central_db)
            transport.online = False
            sync = SessionSyncService(cfg, transport=transport)

            rec = PushRecord(
                repo_slug="acme/demo-repo",
                branch="feat/offline",
                head_sha="deadbeef",
                host_id="dev-laptop",
                ssh_target="dev-laptop",
                client_id="codex-cli",
                session_id="codex-uuid-1",
                session_name="Offline resilience",
                cwd="/work/demo-repo",
                resumable=True,
                pushed_at="2026-12-06T03:00:00Z",
            )
            synced_now, count = sync.record_local_and_sync(rec)
            self.assertFalse(synced_now)
            self.assertEqual(count, 0)

            # While offline, query falls back cleanly to local backup DB
            items, used_fallback = sync.query_branches(target="feat/offline")
            self.assertTrue(used_fallback)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].latest_session.session_id, "codex-uuid-1")  # type: ignore[union-attr]

            # Once central comes back online, sync replays pending record idempotently
            transport.online = True
            replayed = sync.sync_pending()
            self.assertEqual(replayed, 1)
            self.assertEqual(sync.sync_pending(), 0)

            central_items, used_fallback2 = sync.query_branches(target="feat/offline")
            self.assertFalse(used_fallback2)
            self.assertEqual(len(central_items), 1)
            self.assertEqual(central_items[0].latest_session.push_count, 1)  # type: ignore[union-attr]


class SessionAdapterAndHookTests(unittest.TestCase):
    def test_claude_agy_codex_generic_and_custom_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "demo-repo"
            repo_dir.mkdir()

            # 1. Claude CLI & IDE detection with ai-title + worktree JSONL projection
            claude_root = tmp_path / "claude-projects"
            proj_dir = claude_root / encode_claude_project_dir(repo_dir)
            proj_dir.mkdir(parents=True)
            claude_sid = "11111111-2222-3333-4444-555555555555"
            (proj_dir / f"{claude_sid}.jsonl").write_text(
                json.dumps({"type": "user", "gitBranch": "feat/auth", "message": {"content": "Fix auth"}})
                + "\n"
                + json.dumps({"type": "ai-title", "aiTitle": "OAuth token refresh fix"})
                + "\n",
                encoding="utf-8",
            )
            c_cli = ClaudeCliAdapter(projects_dir=claude_root)
            det = c_cli.detect(
                DetectionContext(
                    cwd=repo_dir,
                    branch="feat/auth",
                    env={"CLAUDECODE": "1"},
                    ancestry=("claude",),
                )
            )
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det.client_id, "claude-cli")
            self.assertEqual(det.session_id, claude_sid)
            self.assertEqual(det.session_name, "OAuth token refresh fix")
            self.assertTrue(det.resumable)

            # Claude IDE records session_name even when non-CLI
            c_ide = ClaudeIdeAdapter(projects_dir=claude_root)
            det_ide = c_ide.detect(
                DetectionContext(
                    cwd=repo_dir,
                    branch="feat/auth",
                    env={"CLAUDECODE": "1", "TERM_PROGRAM": "vscode"},
                )
            )
            self.assertIsNotNone(det_ide)
            assert det_ide is not None
            self.assertEqual(det_ide.client_id, "claude-ide")
            self.assertEqual(det_ide.session_name, "OAuth token refresh fix")

            # Worktree projection copies JSONL and adds --fork-session
            wt_dir = tmp_path / "wt-auth"
            wt_dir.mkdir()
            bs = BranchSession(
                id=1,
                branch_record_id=1,
                host_id="dev-laptop",
                ssh_target="",
                client_id="claude-cli",
                session_id=claude_sid,
                session_name="OAuth token refresh fix",
                cwd=str(repo_dir),
                resumable=True,
                last_head_sha="abc",
                push_count=1,
                created_at="",
                updated_at="",
            )
            notes = c_cli.prepare_worktree(
                bs, wt_dir, is_isolated_worktree=True, shared_across_branches=False
            )
            self.assertTrue(notes)
            projected = claude_root / encode_claude_project_dir(wt_dir) / f"{claude_sid}.jsonl"
            self.assertTrue(projected.is_file())
            cmd = c_cli.build_resume_command(bs, wt_dir, is_isolated_worktree=True)
            self.assertEqual(cmd, ["claude", "--resume", claude_sid, "--fork-session"])

            # 2. Agy CLI detection & resume command
            brain_root = tmp_path / "agy-brain"
            agy_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            logs_dir = brain_root / agy_sid / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>Fix feat/auth in {repo_dir}</USER_REQUEST>",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            agy_ad = AgyCliAdapter(brain_dir=brain_root)
            det_agy = agy_ad.detect(
                DetectionContext(
                    cwd=repo_dir,
                    branch="feat/auth",
                    env={
                        "ANTIGRAVITY_AGENT": "1",
                        "CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE": "1",
                    },
                )
            )
            self.assertIsNotNone(det_agy)
            assert det_agy is not None
            self.assertEqual(det_agy.session_id, agy_sid)
            self.assertIn("Fix feat/auth", det_agy.session_name)
            # Static CLAUDE_CODE_* shell exports must NOT trigger ClaudeCliAdapter
            self.assertIsNone(
                c_cli.detect(
                    DetectionContext(
                        cwd=repo_dir,
                        branch="feat/auth",
                        env={
                            "ANTIGRAVITY_AGENT": "1",
                            "CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE": "1",
                        },
                        ancestry=("antigravity",),
                    )
                )
            )
            agy_cmd = agy_ad.build_resume_command(
                BranchSession(**{**bs.to_dict(), "client_id": "agy-cli", "session_id": agy_sid}),
                wt_dir,
                initial_prompt="Fix CI",
            )
            self.assertEqual(agy_cmd, ["agy", "--resume", agy_sid, "-i", "Fix CI"])

            # 3. Codex CLI detection & resume command
            codex_root = tmp_path / "codex-sessions" / "2026" / "12" / "06"
            codex_root.mkdir(parents=True)
            codex_sid = "99999999-8888-7777-6666-555555555555"
            (codex_root / f"rollout-2026-{codex_sid}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": codex_sid,
                            "cwd": str(repo_dir.resolve()),
                            "git": {"branch": "feat/auth"},
                        },
                    }
                )
                + "\n"
                + json.dumps({"role": "user", "content": "Add unit tests for auth"})
                + "\n",
                encoding="utf-8",
            )
            codex_ad = CodexCliAdapter(sessions_dir=tmp_path / "codex-sessions")
            det_codex = codex_ad.detect(
                DetectionContext(cwd=repo_dir, branch="feat/auth", env={"CODEX_SESSION": "1"})
            )
            self.assertIsNotNone(det_codex)
            assert det_codex is not None
            self.assertEqual(det_codex.session_id, codex_sid)
            self.assertEqual(det_codex.session_name, "Add unit tests for auth")
            self.assertEqual(
                codex_ad.build_resume_command(
                    BranchSession(**{**bs.to_dict(), "client_id": "codex-cli", "session_id": codex_sid}),
                    wt_dir,
                ),
                ["codex", "resume", codex_sid],
            )

            # 4. Generic IDE fallback + custom plugin registration
            gen_ad = GenericSessionAdapter()
            det_cur = gen_ad.detect(
                DetectionContext(
                    cwd=repo_dir,
                    branch="feat/auth",
                    env={"TERM_PROGRAM": "cursor", "CODING_BOT_SESSION_NAME": "Auth refactor"},
                )
            )
            assert det_cur is not None
            self.assertEqual(det_cur.client_id, "cursor-ide")
            self.assertEqual(det_cur.session_name, "Auth refactor")

            class _CustomAdapter(SessionAdapter):
                client_id = "custom-cli"
                display_name = "Custom CLI"
                resumable = True
                priority = 5

                def detect(self, ctx: DetectionContext) -> DetectedSession | None:
                    return None

                def build_resume_command(self, session, target_cwd, **kwargs):
                    return ["custom", "--resume", session.session_id]

            register_session_adapter(_CustomAdapter())
            try:
                self.assertIn("custom-cli", registered_session_adapters())
            finally:
                unregister_session_adapter("custom-cli")
            self.assertNotIn("custom-cli", registered_session_adapters())

    def test_chained_pre_push_hook_preserves_repo_local_hook_and_ssh_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = HookConfig(
                host_id="dev-laptop",
                ssh_target="dev-laptop",
                report_mode="ssh",
                bot_ssh_target="bot-server",
            )
            cfg_path = save_hook_config(cfg, tmp_path / "hook.toml")
            reloaded = load_hook_config(cfg_path)
            self.assertEqual(reloaded.host_id, "dev-laptop")  # type: ignore[union-attr]
            self.assertEqual(reloaded.bot_ssh_target, "bot-server")  # type: ignore[union-attr]

            # Bidirectional SSH check: forward succeeds, reverse fails
            calls: list[list[str]] = []

            def _fake_run(argv, **kwargs):
                calls.append(list(argv))
                if "ping" in " ".join(argv):
                    return subprocess.CompletedProcess(argv, 0, stdout="ok:bot-server", stderr="")
                return subprocess.CompletedProcess(argv, 255, stdout="", stderr="Connection refused")

            fwd_ok, rev_ok, msgs = verify_bidirectional_ssh(cfg, run_cmd=_fake_run)
            self.assertTrue(fwd_ok)
            self.assertFalse(rev_ok)
            self.assertEqual(len(calls), 2)
            self.assertTrue(any("Reverse SSH" in m and "FAILED" in m for m in msgs))

            # Chained pre-push hook executes repo-local hook and preserves its exit code
            repo = tmp_path / "repo"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            marker = tmp_path / "local-hook-ran.txt"
            local_hook = repo / ".git" / "hooks" / "pre-push"
            local_hook.write_text(
                f"#!/bin/sh\necho \"$1:$2\" > {marker}\nexit 42\n",
                encoding="utf-8",
            )
            os.chmod(local_hook, stat.S_IRWXU)

            global_hook = install_global_pre_push_hook(
                hook_config_path=cfg_path,
                hooks_dir=tmp_path / "hooks",
                configure_git_global=False,
            )
            proc = subprocess.run(
                [str(global_hook), "origin", "git@github.com:acme/demo.git"],
                input="refs/heads/main 1111111111111111111111111111111111111111 refs/heads/main 0000000000000000000000000000000000000000\n",
                cwd=str(repo),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 42)
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), "origin:git@github.com:acme/demo.git")


class SafeAttachAndInboxIntegrationTests(unittest.TestCase):
    def test_safe_worktree_isolates_when_main_dir_switched_to_another_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "demo-repo"
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "a@b.c"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # Create PR A branch, commit, then switch main dir to PR B with dirty uncommitted work
            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/pr-a"], check=True, capture_output=True)
            (repo / "a.txt").write_text("pr a\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "pr a"], check=True, capture_output=True)

            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/pr-b", "main"], check=True, capture_output=True)
            (repo / "wip.txt").write_text("in progress pr b\n", encoding="utf-8")

            # Attaching to PR A MUST create an isolated worktree without disturbing PR B
            prepared = prepare_safe_worktree(
                original_cwd=repo,
                repo_slug="acme/demo-repo",
                branch="feat/pr-a",
                pr_number=101,
                worktrees_root=tmp_path / "attach-worktrees",
            )
            self.assertTrue(prepared.is_isolated_worktree)
            self.assertNotEqual(prepared.target_cwd, repo.resolve())
            self.assertTrue((prepared.target_cwd / "a.txt").is_file())
            # Verify main directory is still untouched on feat/pr-b with wip.txt intact
            cur_br = subprocess.run(
                ["git", "-C", str(repo), "branch", "--show-current"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(cur_br, "feat/pr-b")
            self.assertTrue((repo / "wip.txt").is_file())

            # Remote host session produces SSH hop command
            remote_sess = BranchSession(
                id=1,
                branch_record_id=1,
                host_id="dev-laptop",
                ssh_target="dev-laptop",
                client_id="agy-cli",
                session_id="agy-1234",
                session_name="PR A",
                cwd="/Users/dev/demo-repo",
                resumable=True,
                last_head_sha="abc",
                push_count=1,
                created_at="",
                updated_at="",
            )
            tr_branch = TrackedBranch(
                id=1,
                repo_slug="acme/demo-repo",
                branch="feat/pr-a",
                pr_number=101,
                pr_title="PR A",
                pr_url="",
                pr_state="open",
                remote_url="",
                created_at="",
                updated_at="",
                sessions=(remote_sess,),
            )
            remote_plan = build_attach_plan(
                branch_record=tr_branch,
                session=remote_sess,
                local_host_id="bot-server",
            )
            self.assertTrue(remote_plan.is_remote)
            self.assertIsNotNone(remote_plan.command)
            assert remote_plan.command is not None
            self.assertEqual(remote_plan.command[:3], ["ssh", "-t", "dev-laptop"])

    def test_inbox_backfills_pr_and_enriches_ci_alert_plus_channel_sessions_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = make_test_config(tmp_path)
            cfg = cfg.__class__(
                general=cfg.general,
                providers=cfg.providers,
                repos=cfg.repos,
                agents=cfg.agents,
                notifications=cfg.notifications,
                weixin=cfg.weixin,
                inbox=InboxConfig(enabled=True),
            )
            class _InboxProvider(FakeProvider):
                def __init__(self) -> None:
                    super().__init__()
                    self.statuses: dict[str, list[CheckStatus]] = {}

                def list_open_prs(self, repo_slug: str, limit: int = 50) -> list[IssueOrPR]:
                    return [v for v in self.issues.values() if v.is_pr and v.state == "open"]

                def list_commit_checks(self, repo_slug: str, ref: str) -> list[CheckStatus]:
                    return list(self.statuses.get(ref, []))

            provider = _InboxProvider()
            provider.issues[88] = IssueOrPR(
                number=88,
                title="Fix flaky test",
                body="",
                author="alice",
                is_pr=True,
                state="open",
                base_branch="main",
                head_branch="feat/flaky-fix",
                head_sha="sha88",
                html_url="https://git.example.com/acme/demo-repo/pulls/88",
            )
            provider.statuses["sha88"] = [
                CheckStatus(context="unit-tests", state="failure", description="1 failed")
            ]

            store = StateStore(tmp_path / "state.db")
            ledger = SessionLedger(store.db_path)
            rec_notifier = _RecordingNotifier()
            try:
                # Register push BEFORE PR #88 is bound
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/flaky-fix",
                        head_sha="sha88",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-88-abcdef",
                        session_name="Fix flaky unit test",
                        cwd="/work/demo-repo",
                        resumable=True,
                    ),
                    mark_synced=True,
                )
                watcher = InboxWatcher(
                    config=cfg,
                    store=store,
                    providers={"gitea": provider},
                    notifier=rec_notifier,
                    session_ledger=ledger,
                )
                # Baseline poll backfills PR #88 without notifying
                watcher.poll_once()
                bound = ledger.get_by_repo_pr("acme/demo-repo", 88)
                self.assertIsNotNone(bound)
                assert bound is not None
                self.assertEqual(bound.pr_number, 88)

                # Subsequent CI failure on new SHA emits alert enriched with origin session + attach cmd
                provider.issues[88] = IssueOrPR(
                    number=88,
                    title="Fix flaky test",
                    body="",
                    author="alice",
                    is_pr=True,
                    state="open",
                    base_branch="main",
                    head_branch="feat/flaky-fix",
                    head_sha="sha88b",
                    html_url="https://git.example.com/acme/demo-repo/pulls/88",
                )
                provider.statuses["sha88b"] = [
                    CheckStatus(context="unit-tests", state="failure", description="still failing")
                ]
                watcher.poll_once()
                ci_events = [e for e in rec_notifier.events if e.event_type == "ci_failed"]
                self.assertEqual(len(ci_events), 1)
                details_blob = "\n".join(ci_events[0].details)
                self.assertIn("dev-laptop · claude-cli", details_blob)
                self.assertIn("Fix flaky unit test", details_blob)
                self.assertIn("coding-bot attach demo-repo#88", details_blob)
            finally:
                ledger.close()
                store.close()

            # Verify daemon channel `sessions` / `会话` command
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=FakeGitMgr(tmp_path),
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _c, _wr: FakeRunner(name, []),
                token_resolver=lambda _c: "tok",
                channels=[],
                start_workers=False,
            )
            try:
                daemon.session_ledger.record_push(
                    PushRecord(
                        repo_slug="acme/demo-repo",
                        branch="feat/flaky-fix",
                        head_sha="sha88b",
                        host_id="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-88-abcdef",
                        session_name="Fix flaky unit test",
                        resumable=True,
                    ),
                    mark_synced=True,
                )
                reply = daemon.handle_channel_message(
                    InboundMessage(channel="weixin", msg_id="m1", user_id="u1", text="会话")
                )
                self.assertIn("PR/分支会话台账", reply)
                self.assertIn("Fix flaky unit test", reply)
            finally:
                daemon.stop()

    def test_install_git_hook_smart_defaults_install_service_timeout_zero_and_windows_helpers(
        self,
    ) -> None:
        from unittest import mock

        from coding_bot import cli, platform_utils
        from coding_bot.config import ConfigError, load_config

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hook_cfg_path = tmp_path / "hook.toml"
            hooks_dir = tmp_path / "hooks"

            # 1. `coding-bot install git-hook --label dev-box` auto-infers local mode & ssh_target
            rc = cli.main(
                [
                    "install",
                    "git-hook",
                    "--label",
                    "dev-box",
                    "--hook-config",
                    str(hook_cfg_path),
                    "--hooks-dir",
                    str(hooks_dir),
                    "--no-git-global",
                ]
            )
            self.assertEqual(rc, 0)
            loaded = load_hook_config(hook_cfg_path)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.host_id, "dev-box")
            self.assertEqual(loaded.ssh_target, "dev-box")
            self.assertEqual(loaded.report_mode, "local")
            hook_text = (hooks_dir / "pre-push").read_text(encoding="utf-8")
            self.assertIn("MINGW*|MSYS*|CYGWIN*", hook_text)

            # 2. `coding-bot install git-hook --bot-host bot-srv --label laptop --skip-check`
            # auto-infers --mode ssh and --ssh-target laptop
            rc2 = cli.main(
                [
                    "install",
                    "git-hook",
                    "--bot-host",
                    "bot-srv",
                    "--label",
                    "laptop",
                    "--hook-config",
                    str(hook_cfg_path),
                    "--hooks-dir",
                    str(hooks_dir),
                    "--no-git-global",
                    "--skip-check",
                ]
            )
            self.assertEqual(rc2, 0)
            loaded2 = load_hook_config(hook_cfg_path)
            assert loaded2 is not None
            self.assertEqual(loaded2.report_mode, "ssh")
            self.assertEqual(loaded2.bot_ssh_target, "bot-srv")
            self.assertEqual(loaded2.ssh_target, "laptop")

            # 3. `coding-bot sessions` top-level shortcut works
            self.assertEqual(
                cli.main(
                    [
                        "sessions",
                        "--hook-config",
                        str(hook_cfg_path),
                        "--db",
                        str(tmp_path / "empty.db"),
                    ]
                ),
                0,
            )

            # 4. `timeout_sec = 0` accepted for active-keepalive mode; negative rejected
            cfg_path = tmp_path / "cfg.toml"
            cfg_path.write_text(
                """
[general]
triggers = ["@bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
default_timeout_sec = 0
work_root = "~/.coding-bot"

[general.mode_defaults.dev]
effort = "high"
timeout_sec = 0

[providers.g]
type = "gitea"
base_url = "https://git.example.com"
allowed_users = ["alice"]
token_env = "TOK"

[[repos]]
provider = "g"
slug = "org/repo"

[agents.agy]
bin = "agy"
default_model = "neon"
""",
                encoding="utf-8",
            )
            cfg_ok = load_config(cfg_path)
            self.assertEqual(cfg_ok.general.default_timeout_sec, 0)
            self.assertEqual(cfg_ok.get_mode_defaults("dev").timeout_sec, 0)

            # 5. `coding-bot install service` supports linux & windows manifests
            linux_unit = tmp_path / "coding-bot.service"
            win_ps1 = tmp_path / "install-task.ps1"
            self.assertEqual(
                cli.main(
                    [
                        "install",
                        "service",
                        "--platform",
                        "linux",
                        "--config",
                        str(cfg_path),
                        "--output",
                        str(linux_unit),
                    ]
                ),
                0,
            )
            self.assertIn("[Service]", linux_unit.read_text(encoding="utf-8"))
            self.assertEqual(
                cli.main(
                    [
                        "install",
                        "service",
                        "--platform",
                        "windows",
                        "--config",
                        str(cfg_path),
                        "--output",
                        str(win_ps1),
                    ]
                ),
                0,
            )
            self.assertIn("Register-ScheduledTask", win_ps1.read_text(encoding="utf-8"))

            # Negative timeout_sec still fails validation
            bad_cfg = tmp_path / "bad.toml"
            bad_cfg.write_text(
                cfg_path.read_text(encoding="utf-8").replace("default_timeout_sec = 0", "default_timeout_sec = -5"),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(bad_cfg)

            # 6. Windows platform helper isolation check
            with mock.patch.object(platform_utils, "is_windows", return_value=True):
                kwargs = platform_utils.popen_group_kwargs()
                self.assertIn("creationflags", kwargs)
                self.assertNotIn("start_new_session", kwargs)

    def test_noise_filtering_prune_pr_mine_filters_and_claude_worktree_detection(self) -> None:
        from coding_bot.sessions.cli import _parse_pre_push_stdin
        from coding_bot.sessions.ledger import is_network_git_remote, is_temp_directory

        # 1. Remote & temp-dir filtering
        self.assertTrue(is_network_git_remote("https://github.com/acme/repo.git"))
        self.assertTrue(is_network_git_remote("git@github.com:acme/repo.git"))
        self.assertTrue(is_network_git_remote("ssh://git@git.example.com:2222/org/repo"))
        self.assertFalse(is_network_git_remote("/var/folders/5k/abc/T/tmp.xyz/origin.git"))
        self.assertFalse(is_network_git_remote("file:///tmp/origin.git"))
        self.assertFalse(is_network_git_remote("./local-origin"))
        self.assertFalse(is_network_git_remote("C:\\temp\\origin.git"))
        self.assertTrue(is_temp_directory(Path("/var/folders/5k/abc/T/tmp.xyz/work")))
        self.assertTrue(is_temp_directory(Path("/tmp/test-repo")))

        # 2. _parse_pre_push_stdin ignores refs/pull/* and refs/tags/*
        raw_stdin = (
            "refs/heads/feat/real 1111111111111111111111111111111111111111 refs/heads/feat/real 0000000000000000000000000000000000000000\n"
            "HEAD 2222222222222222222222222222222222222222 refs/pull/904/head 0000000000000000000000000000000000000000\n"
            "refs/tags/v1.0 3333333333333333333333333333333333333333 refs/tags/v1.0 0000000000000000000000000000000000000000\n"
        )
        self.assertEqual(
            _parse_pre_push_stdin(raw_stdin),
            [("feat/real", "1111111111111111111111111111111111111111")],
        )

        # 3. --prs / --open / host filtering & prune_local_noise
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = SessionLedger(tmp_path / "state.db")
            try:
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/app",
                        branch="feat/a",
                        head_sha="aaa",
                        host_id="dev-laptop",
                        client_id="claude-cli",
                        session_id="sid-1",
                        remote_url="https://git.example.com/acme/app.git",
                    ),
                    mark_synced=True,
                )
                ledger.bind_pr("acme/app", "feat/a", 10, pr_state="open")
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/app",
                        branch="feat/unopened",
                        head_sha="bbb",
                        host_id="dev-laptop",
                        client_id="claude-cli",
                        session_id="sid-2",
                        remote_url="https://git.example.com/acme/app.git",
                    ),
                    mark_synced=True,
                )
                ledger.record_push(
                    PushRecord(
                        repo_slug="var/folders/5k/tmp/origin",
                        branch="refs/pull/901/head",
                        head_sha="ccc",
                        host_id="dev-laptop",
                        client_id="claude-cli",
                        remote_url="/var/folders/5k/tmp/origin.git",
                    ),
                    mark_synced=True,
                )
                prs_only = ledger.list_branches(host_id="dev-laptop", pr_only=True, open_only=True)
                self.assertEqual(len(prs_only), 1)
                self.assertEqual(prs_only[0].pr_number, 10)

                pruned = ledger.prune_local_noise()
                self.assertEqual(pruned, 1)
                self.assertEqual(len(ledger.list_branches()), 2)
            finally:
                ledger.close()

            # 4. Claude worktree session detection resolves parent main repo project dir
            main_repo = tmp_path / "main-repo"
            subprocess.run(["git", "init", "-b", "main", str(main_repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "a@b.c"], check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Tester"], check=True)
            (main_repo / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(main_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(main_repo), "commit", "-m", "init"], check=True, capture_output=True)
            wt_dir = tmp_path / "sibling-wt"
            subprocess.run(
                ["git", "-C", str(main_repo), "worktree", "add", "-b", "feat/wt", str(wt_dir)],
                check=True,
                capture_output=True,
            )

            claude_root = tmp_path / "claude-projects"
            main_proj = claude_root / encode_claude_project_dir(main_repo)
            main_proj.mkdir(parents=True)
            wt_sid = "22222222-3333-4444-5555-666666666666"
            (main_proj / f"{wt_sid}.jsonl").write_text(
                json.dumps({"type": "user", "gitBranch": "feat/wt", "message": {"content": "Fix wt"}})
                + "\n"
                + json.dumps({"type": "ai-title", "aiTitle": "Worktree PR fix"})
                + "\n",
                encoding="utf-8",
            )
            adapter = ClaudeCliAdapter(projects_dir=claude_root)
            det = adapter.detect(
                DetectionContext(cwd=wt_dir, branch="feat/wt", env={"CLAUDECODE": "1"})
            )
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det.session_id, wt_sid)
            self.assertEqual(det.session_name, "Worktree PR fix")
            self.assertTrue(det.resumable)


if __name__ == "__main__":
    unittest.main()
