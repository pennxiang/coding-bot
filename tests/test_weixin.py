"""Tests for zero-dependency personal WeChat ClawBot (iLink client, notifier, bridge, daemon routing)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from coding_bot.config import WeixinConfig
from coding_bot.daemon import CodingBotDaemon
from coding_bot.models import ForgeEvent, IssueOrPR
from coding_bot.notifier import ProgressSnapshot
from coding_bot.quota import QuotaBucket, QuotaReport
from coding_bot.weixin import (
    WeixinBridge,
    WeixinCredentials,
    WeixinILinkClient,
    WeixinMessage,
    WeixinNotifier,
    WeixinStateCache,
    load_weixin_credentials,
    save_weixin_credentials,
)
from tests.helpers import make_test_config
from tests.test_daemon import FakeGitMgr, FakeProvider, FakeRunner


class _FakeResp:
    def __init__(self, data: dict) -> None:
        self._raw = json.dumps(data).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class WeixinTests(unittest.TestCase):
    def test_ilink_qr_getupdates_sendmessage_and_chunking(self) -> None:
        captured: list[tuple[str, str, dict, dict | None]] = []

        def fake_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            headers = {k.lower(): v for k, v in req.header_items()}
            captured.append((req.get_method(), req.full_url, headers, body))
            if "get_bot_qrcode" in req.full_url:
                return _FakeResp({"qrcode": "qr-tok-1", "qrcode_img_content": "https://wx/qr/1"})
            if "get_qrcode_status" in req.full_url:
                return _FakeResp({"status": "confirmed", "bot_token": "tok-abc", "ilink_user_id": "u1@im.wechat"})
            if "getupdates" in req.full_url:
                return _FakeResp(
                    {
                        "ret": 0,
                        "get_updates_buf": "cursor-2",
                        "msgs": [
                            {
                                "msg_id": "m1",
                                "message_type": 1,
                                "from_user_id": "u1@im.wechat",
                                "context_token": "ctx-fresh-1",
                                "item_list": [{"type": 1, "text_item": {"text": "status"}}],
                            },
                            {
                                "msg_id": "m2-echo",
                                "message_type": 2,
                                "from_user_id": "u1@im.wechat",
                                "context_token": "ctx-echo",
                                "item_list": [{"type": 1, "text_item": {"text": "bot echo"}}],
                            },
                        ],
                    }
                )
            if "sendmessage" in req.full_url:
                if body["msg"]["context_token"] == "ctx-expired":
                    return _FakeResp({"ret": -2, "errmsg": "prepare failed"})
                return _FakeResp({"ret": 0})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        client = WeixinILinkClient(bot_token="tok-abc", urlopen=fake_urlopen)
        qr_tok, qr_url = client.fetch_qrcode()
        self.assertEqual(qr_tok, "qr-tok-1")
        self.assertEqual(qr_url, "https://wx/qr/1")
        self.assertEqual(client.poll_qrcode_status(qr_tok)["status"], "confirmed")

        cursor, msgs = client.get_updates("")
        self.assertEqual(cursor, "cursor-2")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].text, "status")
        self.assertEqual(msgs[0].context_token, "ctx-fresh-1")

        # Verify send_text exact payload structure + chunking
        long_text = ("line\n" * 1000).strip()
        ok = client.send_text("u1@im.wechat", long_text, "ctx-fresh-1")
        self.assertTrue(ok)
        send_calls = [c for c in captured if "sendmessage" in c[1]]
        self.assertGreaterEqual(len(send_calls), 2)
        first_headers, first_body = send_calls[0][2], send_calls[0][3]
        self.assertEqual(first_headers.get("authorizationtype"), "ilink_bot_token")
        self.assertEqual(first_headers.get("authorization"), "Bearer tok-abc")
        self.assertTrue(first_headers.get("x-wechat-uin"))
        assert first_body is not None
        self.assertEqual(first_body["base_info"]["channel_version"], "1.0.2")
        self.assertEqual(first_body["msg"]["message_type"], 2)
        self.assertEqual(first_body["msg"]["message_state"], 2)
        self.assertEqual(first_body["msg"]["context_token"], "ctx-fresh-1")
        self.assertEqual(first_body["msg"]["item_list"][0]["type"], 1)

        # Expired context_token returns False cleanly without raising
        self.assertFalse(client.send_text("u1@im.wechat", "hi", "ctx-expired"))

    def test_credentials_save_permissions_and_notifier_no_progress_spam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cred_file = tmp_path / "weixin-auth.json"
            creds = WeixinCredentials(
                bot_token="secret-ilink-tok",
                base_url="https://ilinkai.weixin.qq.com",
                bot_id="bot-1",
                user_id="owner@im.wechat",
            )
            save_weixin_credentials(creds, cred_file)
            mode = stat.S_IMODE(os.stat(cred_file).st_mode)
            self.assertEqual(mode, 0o600)

            loaded = load_weixin_credentials(
                WeixinConfig(enabled=True, credentials_path=cred_file)
            )
            assert loaded is not None
            self.assertEqual(loaded.bot_token, "secret-ilink-tok")
            self.assertEqual(loaded.user_id, "owner@im.wechat")

            sent: list[tuple[str, str, str]] = []

            class _StubClient(WeixinILinkClient):
                def send_text(self, to_user_id: str, text: str, context_token: str, **kwargs) -> bool:
                    sent.append((to_user_id, text, context_token))
                    return True

            cache = WeixinStateCache(tmp_path / "wx-state.json")
            cache.update_context("owner@im.wechat", "ctx-99")
            notifier = WeixinNotifier(_StubClient(), cache, preferred_user_id="owner@im.wechat")

            snap = ProgressSnapshot(
                job_id="job-1",
                bot_name="Coding Bot",
                repo_slug="acme/demo-repo",
                issue_number=101,
                mode="ask",
                backend="agy",
                model_id="gemini-4-neon-high",
                elapsed_sec=120.0,
                total_tokens=9999,
            )
            notifier.on_job_started(snap)
            notifier.on_job_progress(snap)
            self.assertEqual(len(sent), 0)  # No spam on start/progress

            notifier.on_job_finished(snap, status="succeeded", pr_url="https://git.example.com/pr/1")
            notifier.on_quota_warning("Gemini 5h: 10%")
            notifier.on_forge_event(
                ForgeEvent(
                    event_type="ci_failed",
                    repo_key="gitea:acme/demo-repo",
                    repo_slug="acme/demo-repo",
                    issue_number=101,
                    is_pr=True,
                    item_title="Test PR",
                    author="",
                    summary="失败项：",
                    details=("• unit-test (2 failed)",),
                    html_url="https://git.example.com/pr/101",
                    action_hint="demo-repo #101 debug 分析 CI 失败原因",
                )
            )
            self.assertEqual(len(sent), 3)
            self.assertIn("完成", sent[0][1])
            self.assertIn("配额预警", sent[1][1])
            self.assertIn("❌ [CI 失败] demo-repo #101", sent[2][1])
            self.assertIn("demo-repo #101 debug", sent[2][1])

    def test_weixin_bridge_and_daemon_bidirectional_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = make_test_config(tmp_path)
            provider = FakeProvider()
            provider.issues[101] = IssueOrPR(
                number=101,
                title="Rate limit issue",
                body="desc",
                author="alice",
                is_pr=False,
                state="open",
                base_branch="main",
            )
            git_mgr = FakeGitMgr(tmp_path)
            runner_calls: list[tuple[str, str]] = []
            fake_report = QuotaReport(
                buckets=(
                    QuotaBucket("Gemini Models", "gemini-5h", "5h", "5h", 0.88, "2026-12-04T18:00:00Z"),
                )
            )
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=git_mgr,
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _cfg, _wr: FakeRunner(name, runner_calls),
                token_resolver=lambda _c: "tok",
                quota_fetcher=lambda _bin: fake_report,
            )
            try:
                replies: list[tuple[str, str]] = []

                class _PollClient(WeixinILinkClient):
                    def __init__(self, batch: list[WeixinMessage]) -> None:
                        super().__init__(bot_token="tok")
                        self._batch = batch

                    def get_updates(self, cursor: str = "", timeout_sec: int = 40):
                        b, self._batch = self._batch, []
                        return "cur-next", b

                    def send_text(self, to_user_id: str, text: str, context_token: str, **kwargs) -> bool:
                        replies.append((to_user_id, text))
                        return True

                incoming = [
                    WeixinMessage("m0", "stranger@im.wechat", "status", "ctx-0", {}),
                    WeixinMessage("m1", "owner@im.wechat", "usage", "ctx-1", {}),
                    WeixinMessage("m2", "owner@im.wechat", "demo-repo #101 ask 分析这个问题", "ctx-2", {}),
                ]
                cache = WeixinStateCache(tmp_path / "wx-state.json")
                bridge = WeixinBridge(
                    client=_PollClient(incoming),
                    state_cache=cache,
                    allowed_user_ids=("owner@im.wechat",),
                    on_message=daemon.handle_weixin_message,
                )
                handled = bridge.poll_once()
                daemon.drain_queues()

                self.assertEqual(handled, 2)  # stranger ignored
                self.assertEqual(len(replies), 2)
                self.assertIn("88.0%", replies[0][1])
                self.assertIn("已接单", replies[1][1])
                self.assertEqual(len(runner_calls), 1)
                self.assertEqual(len(provider.posted), 1)
                self.assertEqual(len(provider.updated), 1)
            finally:
                daemon.stop()

    def test_weixin_natural_language_readonly_chat_resume_reset_and_claude_guard(self) -> None:
        from dataclasses import replace

        from coding_bot.config import WeixinConfig
        from coding_bot.daemon import CodingBotDaemon
        from coding_bot.models import AgentResult
        from tests.helpers import make_test_config
        from tests.test_daemon import FakeGitMgr, FakeProvider

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_root = tmp_path / "ws"
            (ws_root / "demo-repo" / ".git").mkdir(parents=True)
            wx_cfg = WeixinConfig(
                enabled=False,
                allowed_user_ids=("owner@im.wechat",),
                chat_enabled=True,
                chat_backend="agy",
                chat_effort="medium",
                chat_timeout_sec=120,
                chat_session_ttl_hours=24,
            )
            base_cfg = make_test_config(tmp_path)
            cfg = replace(
                base_cfg,
                general=replace(base_cfg.general, workspace_roots=(ws_root,)),
                weixin=wx_cfg,
            )
            calls: list[dict] = []

            class _ChatRunner:
                def execute(self, **kwargs):
                    calls.append(kwargs)
                    return AgentResult(
                        success=True,
                        text=f"回答第{len(calls)}轮",
                        structured_json=None,
                        exit_code=0,
                        elapsed_sec=0.1,
                        raw_log_path=tmp_path / "chat.log",
                        session_id="wx-sess-1",
                        input_tokens=10,
                        output_tokens=20,
                        total_tokens=30,
                    )

            cleaned_sessions: list[tuple[str, str]] = []
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=FakeGitMgr(tmp_path),
                provider_factory=lambda _c, _t: FakeProvider(),
                runner_factory=lambda name, _cfg, _wr: _ChatRunner(),
                token_resolver=lambda _c: "tok",
                start_workers=False,
            )
            daemon.cleaner._cleanup_cli_session = (  # type: ignore[method-assign]
                lambda backend, sid: cleaned_sessions.append((backend, sid)) or True
            )
            try:
                # Turn 1: fresh read-only session with workspace catalog
                r1 = daemon.handle_weixin_message(
                    WeixinMessage("c1", "owner@im.wechat", "帮我看下 demo-repo 架构", "ctx-1", {})
                )
                self.assertEqual(r1, "回答第1轮")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["mode"], "ask")
                self.assertFalse(calls[0]["skip_permissions"])
                self.assertEqual(calls[0]["resume_session_id"], "")
                self.assertIn("STRICT READ-ONLY", calls[0]["prompt"])
                self.assertIn(ws_root, calls[0]["extra_dirs"])

                # Turn 2: resumes previous session automatically
                r2 = daemon.handle_weixin_message(
                    WeixinMessage("c2", "owner@im.wechat", "继续细说一下重试逻辑", "ctx-2", {})
                )
                self.assertEqual(r2, "回答第2轮")
                self.assertEqual(calls[1]["resume_session_id"], "wx-sess-1")
                self.assertEqual(calls[1]["prompt"], "继续细说一下重试逻辑")

                # Reset via `new` -> cleans old session and starts fresh on Turn 3
                r_reset = daemon.handle_weixin_message(
                    WeixinMessage("c3", "owner@im.wechat", "new", "ctx-3", {})
                )
                self.assertIn("已开启新对话", r_reset)
                self.assertEqual(cleaned_sessions, [("agy", "wx-sess-1")])

                r3 = daemon.handle_weixin_message(
                    WeixinMessage("c4", "owner@im.wechat", "换个新话题", "ctx-4", {})
                )
                self.assertEqual(r3, "回答第3轮")
                self.assertEqual(calls[2]["resume_session_id"], "")

                # Policy guard: chat_backend = "claude" is rejected
                daemon.config = replace(
                    daemon.config, weixin=replace(wx_cfg, chat_backend="claude")
                )
                r_guard = daemon.handle_weixin_message(
                    WeixinMessage("c5", "owner@im.wechat", "你好", "ctx-5", {})
                )
                self.assertIn("不支持绑定 Claude 订阅", r_guard)
            finally:
                daemon.stop()


if __name__ == "__main__":
    unittest.main()
