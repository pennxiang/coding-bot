"""Tests for the unified bidirectional MessageChannel plugin layer and registry."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coding_bot.channels import (
    InboundHandler,
    InboundMessage,
    MessageChannel,
    compose_channel_notifier,
    create_channels,
    register_channel_type,
    registered_channel_types,
    unregister_channel_type,
)
from coding_bot.channels.welink import WeLinkNotifier, redact_webhook_url
from coding_bot.cli import _resolve_bin_path
from coding_bot.config import WeLinkNotificationConfig, load_config
from coding_bot.daemon import CodingBotDaemon
from coding_bot.models import ForgeEvent, IssueOrPR
from coding_bot.notifier import Notifier, ProgressSnapshot
from coding_bot.weixin import (
    WeixinBridge,
    WeixinILinkClient,
    WeixinNotifier,
    WeixinStateCache,
)
from tests.helpers import make_test_config
from tests.test_daemon import FakeGitMgr, FakeProvider, FakeRunner


class _StubNotifier(Notifier):
    def __init__(self) -> None:
        self.finished: list[str] = []
        self.events: list[ForgeEvent] = []

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_finished(self, snap: ProgressSnapshot, **kwargs) -> None:
        self.finished.append(snap.job_id)

    def on_quota_warning(self, message: str) -> None:
        return None

    def on_forge_event(self, event: ForgeEvent) -> None:
        self.events.append(event)


class _StubBidirectionalChannel(MessageChannel):
    name = "stub_im"

    def __init__(self) -> None:
        self.notifier = _StubNotifier()
        self.started = False
        self.stopped = False
        self.handler: InboundHandler | None = None
        self.sent_replies: list[tuple[str, str, str]] = []

    def as_notifier(self) -> Notifier | None:
        return self.notifier

    def start(self, on_message: InboundHandler) -> None:
        self.started = True
        self.handler = on_message

    def stop(self) -> None:
        self.stopped = True

    def send_reply(self, user_id: str, text: str, reply_context: str = "") -> bool:
        self.sent_replies.append((user_id, text, reply_context))
        return True


class ChannelPluginTests(unittest.TestCase):
    def test_register_and_unregister_channel_plugins(self) -> None:
        stub = _StubBidirectionalChannel()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_test_config(Path(tmp))
            register_channel_type("stub_im", lambda _cfg: stub)
            try:
                self.assertIn("stub_im", registered_channel_types())
                active = create_channels(cfg)
                self.assertIn(stub, active)
                composed = compose_channel_notifier(active)
                composed.on_forge_event(
                    ForgeEvent(
                        event_type="mention",
                        repo_key="gitea:acme/demo-repo",
                        repo_slug="acme/demo-repo",
                        issue_number=9,
                        is_pr=True,
                        item_title="Test",
                        author="bob",
                        summary="hi",
                    )
                )
                self.assertEqual(len(stub.notifier.events), 1)
            finally:
                unregister_channel_type("stub_im")
            self.assertNotIn("stub_im", registered_channel_types())

    def test_daemon_routes_inbound_message_from_custom_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = make_test_config(tmp_path)
            provider = FakeProvider()
            provider.issues[5] = IssueOrPR(
                number=5,
                title="Channel command test",
                body="",
                author="alice",
                is_pr=False,
                state="open",
                base_branch="main",
            )
            stub = _StubBidirectionalChannel()
            runner_calls: list[tuple[str, str]] = []
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=FakeGitMgr(tmp_path),
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _c, _wr: FakeRunner(name, runner_calls),
                token_resolver=lambda _c: "tok",
                channels=[stub],
                start_workers=False,
            )
            try:
                help_reply = daemon.handle_channel_message(
                    InboundMessage(channel="stub_im", msg_id="m1", user_id="u1", text="help")
                )
                self.assertIn("指令帮助", help_reply)

                job_reply = daemon.handle_channel_message(
                    InboundMessage(
                        channel="stub_im",
                        msg_id="m2",
                        user_id="u1",
                        text="demo-repo #5 ask 检查配置",
                    )
                )
                self.assertIn("已接单", job_reply)
                self.assertEqual(len(runner_calls), 1)
                self.assertEqual(len(stub.notifier.finished), 1)
                daemon.request_stop()
                self.assertTrue(daemon._stop_event.is_set())
            finally:
                daemon.stop()
                # Verify stop() is idempotent
                daemon.stop()
            self.assertTrue(stub.stopped)

    def test_welink_notifier_and_config_loading(self) -> None:
        sent_payloads: list[dict] = []

        class _FakeResp:
            def __init__(self, body: str = '{"code":"0","message":"ok"}') -> None:
                self._buf = io.BytesIO(body.encode("utf-8"))

            def read(self) -> bytes:
                return self._buf.read()

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args) -> None:
                return None

        def _fake_urlopen(req, timeout=10):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.toml"
            cfg_path.write_text(
                """
[general]
triggers = ["@bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[notifications.welink]
webhook_url_env = "TEST_WELINK_URL"
events = ["finished", "failed", "quota_warning", "forge_event"]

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
            cfg = load_config(cfg_path)
            self.assertIsNotNone(cfg.notifications.welink)
            assert cfg.notifications.welink is not None

            url = "https://open.welink.huaweicloud.com/api/werobot/v1/webhook/send?token=SECRET123&channel=standard"
            self.assertEqual(
                redact_webhook_url(url),
                "https://open.welink.huaweicloud.com/api/werobot/v1/webhook/send",
            )
            self.assertNotIn("SECRET123", redact_webhook_url(url))

            with mock.patch.dict(os.environ, {"TEST_WELINK_URL": url}):
                active = create_channels(cfg)
                self.assertTrue(any(ch.name == "welink" for ch in active))

            notifier = WeLinkNotifier(
                WeLinkNotificationConfig(webhook_url=url),
                url,
                urlopen=_fake_urlopen,
            )
            notifier.on_forge_event(
                ForgeEvent(
                    event_type="ci_failed",
                    repo_key="g:org/repo",
                    repo_slug="org/repo",
                    issue_number=42,
                    is_pr=True,
                    item_title="Fix race",
                    author="ci-bot",
                    summary="unit tests failed",
                    html_url="https://git.example.com/org/repo/pulls/42",
                )
            )
            notifier.on_job_finished(
                ProgressSnapshot(
                    job_id="job-wl-1",
                    bot_name="Bot",
                    repo_slug="org/repo",
                    issue_number=42,
                    mode="fix",
                    backend="agy",
                    model_id="neon",
                    elapsed_sec=12.0,
                    total_tokens=1500,
                ),
                status="succeeded",
                summary="All checks passed",
            )
            self.assertEqual(len(sent_payloads), 2)
            self.assertEqual(sent_payloads[0]["messageType"], "text")
            self.assertIn("CI 失败", sent_payloads[0]["content"]["text"])
            self.assertIn("timeStamp", sent_payloads[0])
            self.assertEqual(len(sent_payloads[0]["uuid"]), 32)
            self.assertIn("job-wl-1", sent_payloads[1]["content"]["text"])

    def test_weixin_pending_push_queue_and_auto_flush_on_dm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "wx-state.json"
            cache = WeixinStateCache(state_path)
            cache.update_context("u1", "expired-tok")

            sent_texts: list[tuple[str, str, str]] = []
            reject_expired = [True]

            class _FakeClient(WeixinILinkClient):
                def send_text(self, to_user_id: str, text: str, context_token: str, *, timeout_sec: int = 15) -> bool:
                    if reject_expired[0] and context_token == "expired-tok":
                        return False
                    sent_texts.append((to_user_id, text, context_token))
                    return True

                def get_updates(self, cursor: str = "", timeout_sec: int = 40):
                    from coding_bot.weixin import WeixinMessage

                    return (
                        "cur-2",
                        [
                            WeixinMessage(
                                msg_id="m-1",
                                from_user_id="u1",
                                text="status",
                                context_token="fresh-tok",
                                raw={},
                            )
                        ],
                    )

            client = _FakeClient(bot_token="tok")
            notifier = WeixinNotifier(client, cache, preferred_user_id="u1")

            ev = ForgeEvent(
                event_type="mention",
                repo_key="g:org/repo",
                repo_slug="org/repo",
                issue_number=7,
                is_pr=True,
                item_title="Need review",
                author="bob",
                summary="please check",
                dedupe_key="mention:7:1",
            )
            notifier.on_forge_event(ev)
            # Duplicate event_key should dedupe rather than spam queue
            notifier.on_forge_event(ev)
            notifier.on_quota_warning("quota < 15%")
            self.assertEqual(cache.pending_push_count(), 2)

            # Verify persistence across cache reload
            reloaded = WeixinStateCache(state_path)
            self.assertEqual(reloaded.pending_push_count(), 2)

            bridge = WeixinBridge(
                client=client,
                state_cache=reloaded,
                allowed_user_ids=("u1",),
                on_message=lambda _m: "运行正常",
            )
            handled = bridge.poll_once()
            self.assertEqual(handled, 1)
            self.assertEqual(reloaded.pending_push_count(), 0)
            # First message is the reply to "status", second is the flushed digest
            self.assertEqual(len(sent_texts), 2)
            self.assertEqual(sent_texts[0][1], "运行正常")
            self.assertIn("补发离线期间未送达的 2 条通知", sent_texts[1][1])
            self.assertIn("Need review", sent_texts[1][1])
            self.assertIn("quota < 15%", sent_texts[1][1])

    def test_doctor_resolve_bin_expands_tilde(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            bin_file = fake_home / "my-runner"
            bin_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(bin_file, stat.S_IRWXU)
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                self.assertEqual(_resolve_bin_path("~/my-runner"), str(bin_file))
                self.assertIsNone(_resolve_bin_path("~/nonexistent-runner-xyz"))


if __name__ == "__main__":
    unittest.main()
