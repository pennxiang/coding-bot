"""Tests for TelegramNotifier (in-place live status card) and WebhookNotifier."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from coding_bot.config import TelegramNotificationConfig, WebhookNotificationConfig
from coding_bot.models import ForgeEvent
from coding_bot.notifier import ProgressSnapshot, TelegramNotifier, WebhookNotifier


class _FakeResp:
    def __init__(self, data: dict) -> None:
        self._raw = json.dumps(data).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class NotifierTests(unittest.TestCase):
    def _snap(self, elapsed: float = 10.0, step: int = 1) -> ProgressSnapshot:
        return ProgressSnapshot(
            job_id="job-123",
            bot_name="Coding Bot",
            repo_slug="acme/demo-repo",
            issue_number=101,
            mode="dev",
            backend="agy",
            model_id="gemini-4-neon-high",
            elapsed_sec=elapsed,
            step_count=step,
            last_event="agent_response [ACTIVE]",
            total_tokens=12345,
            html_url="https://git.example.com/gitea/acme/demo-repo/issues/101",
        )

    def test_telegram_live_card_silent_start_inplace_edit_and_audible_finish(self) -> None:
        cfg = TelegramNotificationConfig(
            chat_id="999",
            bot_token_env="TG_TOK",
            silent_progress=True,
        )
        notifier = TelegramNotifier(cfg, "bot-secret", progress_interval_sec=0)
        calls: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=15):
            method = req.full_url.rsplit("/", 1)[-1]
            payload = json.loads(req.data.decode("utf-8"))
            calls.append((method, payload))
            return _FakeResp({"ok": True, "result": {"message_id": 77}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            notifier.on_job_started(self._snap(elapsed=0.0, step=0))
            notifier.on_job_progress(self._snap(elapsed=60.0, step=4))
            notifier.on_job_finished(
                self._snap(elapsed=125.0, step=8),
                status="succeeded",
                pr_url="https://git.example.com/gitea/acme/demo-repo/pulls/102",
            )
            notifier.on_quota_warning("Gemini Models (5h): 剩余 10.0%")

        self.assertEqual([m for m, _ in calls], ["sendMessage", "editMessageText", "editMessageText", "sendMessage", "sendMessage"])
        # Start was silent
        self.assertTrue(calls[0][1]["disable_notification"])
        # Progress edited message 77 in place
        self.assertEqual(calls[1][1]["message_id"], 77)
        self.assertIn("1m00s", calls[1][1]["text"])
        # Finish edited message 77 AND sent audible ping
        self.assertEqual(calls[2][1]["message_id"], 77)
        self.assertFalse(calls[3][1]["disable_notification"])
        self.assertIn("pulls/102", calls[3][1]["text"])
        # Quota warning was audible
        self.assertFalse(calls[4][1]["disable_notification"])
        self.assertIn("Quota Warning", calls[4][1]["text"])

    def test_webhook_notifier_filters_configured_events(self) -> None:
        cfg = WebhookNotificationConfig(
            url="https://hooks.example.com/notify",
            events=("finished", "failed"),
        )
        notifier = WebhookNotifier(cfg, progress_interval_sec=0)
        posted: list[dict] = []

        def fake_urlopen(req, timeout=10):
            posted.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"ok": True})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            notifier.on_job_started(self._snap())
            notifier.on_job_progress(self._snap())
            notifier.on_job_finished(self._snap(), status="failed", error="boom", patch_path="/tmp/p.patch")

        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["event"], "failed")
        self.assertEqual(posted[0]["patch_path"], "/tmp/p.patch")

    def test_telegram_and_webhook_forge_event_notifications(self) -> None:
        ev = ForgeEvent(
            event_type="review_changes",
            repo_key="gitea:acme/demo-repo",
            repo_slug="acme/demo-repo",
            issue_number=42,
            is_pr=True,
            item_title="Fix timeout",
            author="bob",
            summary="总评：请处理边界条件",
            details=("• client.py:18 — 增加超时参数",),
            html_url="https://git.example.com/acme/demo-repo/pulls/42",
            action_hint="demo-repo #42 fix 根据 review 意见修改",
            dedupe_key="review:gitea:acme/demo-repo:42:1",
        )
        tg = TelegramNotifier(
            TelegramNotificationConfig(chat_id="999", bot_token_env="TG_TOK"),
            "bot-secret",
        )
        wh = WebhookNotifier(
            WebhookNotificationConfig(
                url="https://hooks.example.com/notify",
                events=("forge_event",),
            )
        )
        tg_sent: list[dict] = []
        wh_sent: list[dict] = []

        def fake_urlopen(req, timeout=15):
            payload = json.loads(req.data.decode("utf-8"))
            if "api.telegram.org" in req.full_url:
                tg_sent.append(payload)
                return _FakeResp({"ok": True, "result": {"message_id": 88}})
            wh_sent.append(payload)
            return _FakeResp({"ok": True})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            tg.on_forge_event(ev)
            wh.on_forge_event(ev)

        self.assertEqual(len(tg_sent), 1)
        self.assertIn("🔴 [Review 要求修改] demo-repo #42", tg_sent[0]["text"])
        self.assertIn("client.py:18", tg_sent[0]["text"])
        self.assertEqual(len(wh_sent), 1)
        self.assertEqual(wh_sent[0]["event"], "forge_event")
        self.assertEqual(wh_sent[0]["event_type"], "review_changes")
        self.assertEqual(wh_sent[0]["issue_number"], 42)


if __name__ == "__main__":
    unittest.main()
