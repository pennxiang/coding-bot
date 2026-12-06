"""Tests for the unified bidirectional MessageChannel plugin layer and registry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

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
from coding_bot.daemon import CodingBotDaemon
from coding_bot.models import ForgeEvent, IssueOrPR
from coding_bot.notifier import Notifier, ProgressSnapshot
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
            finally:
                daemon.stop()
            self.assertTrue(stub.stopped)


if __name__ == "__main__":
    unittest.main()
