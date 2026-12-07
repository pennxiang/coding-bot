"""Unit tests for L0 (LAN watch inbox stream, --notify, digest state/repo filters) and L2 (Bark E2EE)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from coding_bot.channels import create_channels, registered_channel_types
from coding_bot.channels.bark import (
    BarkNotifier,
    encrypt_bark_payload,
    resolve_bark_encryption_key,
)
from coding_bot.cli import main as cli_main
from coding_bot.config import BarkNotificationConfig, ConfigError, InboxConfig, load_config
from coding_bot.inbox import InboxWatcher
from coding_bot.models import ForgeEvent
from coding_bot.notifier import NullNotifier
from coding_bot.sessions import HookConfig, PushRecord, SessionLedger
from coding_bot.sessions.cli import send_desktop_notification
from coding_bot.sessions.transport import SshTransport
from coding_bot.store import StateStore
from tests.helpers import make_test_config


class _FakeHttpResponse:
    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None


class BarkChannelTests(unittest.TestCase):
    def test_bark_registered_in_channel_registry(self) -> None:
        self.assertIn("bark", registered_channel_types())

    def test_bark_plaintext_and_aes256_encrypted_push_roundtrip(self) -> None:
        captured: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=10):
            captured.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeHttpResponse({"code": 200, "message": "success"})

        cfg = BarkNotificationConfig(
            server_url="http://127.0.0.1:8080",
            device_key="dev-key-123",
            group="pr-alerts",
            level="active",
        )
        ev = ForgeEvent(
            event_type="ci_failed",
            repo_key="gitea:acme/demo-repo",
            repo_slug="acme/demo-repo",
            issue_number=42,
            is_pr=True,
            item_title="Fix build",
            author="ci-bot",
            summary="Failed step: UT",
            details=("• UT failed",),
            html_url="https://git.example.com/acme/demo-repo/pulls/42",
            dedupe_key="ci:42",
        )

        # 1. Plaintext push
        notifier_plain = BarkNotifier(cfg, "dev-key-123", urlopen=fake_urlopen)
        notifier_plain.on_forge_event(ev)
        self.assertEqual(len(captured), 1)
        url, body = captured[0]
        self.assertEqual(url, "http://127.0.0.1:8080/push")
        self.assertEqual(body["device_key"], "dev-key-123")
        self.assertEqual(body["level"], "timeSensitive")  # elevated for ci_failed
        self.assertEqual(body["group"], "pr-alerts")
        self.assertIn("demo-repo #42", body["title"])
        self.assertIn("Failed step: UT", body["body"])
        self.assertNotIn("ciphertext", body)

        # 2. AES-256-CBC end-to-end encrypted push (decrypt with openssl to verify exact payload)
        aes_key = b"0123456789abcdef0123456789abcdef"  # 32 bytes -> AES-256-CBC
        notifier_enc = BarkNotifier(cfg, "dev-key-123", encryption_key=aes_key, urlopen=fake_urlopen)
        notifier_enc.on_forge_event(ev)
        self.assertEqual(len(captured), 2)
        _, enc_body = captured[1]
        self.assertEqual(enc_body["device_key"], "dev-key-123")
        self.assertNotIn("title", enc_body)
        self.assertNotIn("body", enc_body)
        self.assertIn("ciphertext", enc_body)
        self.assertEqual(len(enc_body["iv"].encode("utf-8")), 16)

        dec = subprocess.run(
            [
                "openssl",
                "enc",
                "-d",
                "-aes-256-cbc",
                "-K",
                aes_key.hex(),
                "-iv",
                enc_body["iv"].encode("utf-8").hex(),
                "-base64",
                "-A",
            ],
            input=enc_body["ciphertext"].encode("ascii"),
            capture_output=True,
            check=True,
        )
        inner = json.loads(dec.stdout.decode("utf-8"))
        self.assertIn("demo-repo #42", inner["title"])
        self.assertIn("Failed step: UT", inner["body"])
        self.assertEqual(inner["url"], "https://git.example.com/acme/demo-repo/pulls/42")

    def test_bark_config_and_encryption_key_validation(self) -> None:
        base_toml = """
[general]
triggers = ["@bot"]
reply_marker = "<!-- bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "/tmp/coding-bot-bark-test"

[providers.gitea]
type = "gitea"
base_url = "https://git.example.com"
allowed_users = ["alice"]
token_env = "TOK"

[[repos]]
provider = "gitea"
slug = "acme/demo"

[agents.agy]
bin = "agy"
default_model = "m"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(
                base_toml
                + '\n[notifications.bark]\nserver_url = "http://127.0.0.1:8080"\n'
                + 'device_key_env = "TEST_BARK_DEV_KEY"\n'
                + 'encryption_key_env = "TEST_BARK_AES_KEY"\n',
                encoding="utf-8",
            )
            loaded = load_config(p)
            assert loaded.notifications.bark is not None
            self.assertEqual(loaded.notifications.bark.server_url, "http://127.0.0.1:8080")

            # Valid 32-byte key builds BarkChannel
            with mock.patch.dict(
                os.environ,
                {
                    "TEST_BARK_DEV_KEY": "k-xyz",
                    "TEST_BARK_AES_KEY": "a" * 32,
                },
            ):
                key_bytes = resolve_bark_encryption_key(loaded.notifications.bark)
                self.assertEqual(len(key_bytes or b""), 32)
                channels = create_channels(loaded)
                self.assertTrue(any(c.name == "bark" for c in channels))

            # Invalid key length fails fast
            with mock.patch.dict(os.environ, {"TEST_BARK_AES_KEY": "too-short"}):
                with self.assertRaises(ConfigError):
                    resolve_bark_encryption_key(loaded.notifications.bark)

            # Invalid encrypt_bark_payload key length raises ValueError
            with self.assertRaises(ValueError):
                encrypt_bark_payload({"title": "x"}, b"short")


class LanWatchAndDigestFilterTests(unittest.TestCase):
    def test_inbox_details_persistence_incremental_stream_and_watch_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.db"
            store = StateStore(db_path)
            ledger = SessionLedger(db_path)
            try:
                # Record two PRs in two different repos
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/alpha-repo",
                        branch="feat/a",
                        head_sha="111aaaa",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-a",
                        session_name="Feature A",
                        cwd="/work/alpha",
                        pushed_at=now_iso,
                    ),
                    mark_synced=True,
                )
                ledger.bind_pr(
                    "acme/alpha-repo",
                    "feat/a",
                    10,
                    pr_title="Alpha merged PR",
                    pr_state="merged",
                )
                ledger.record_push(
                    PushRecord(
                        repo_slug="acme/beta-repo",
                        branch="feat/b",
                        head_sha="222bbbb",
                        host_id="dev-laptop",
                        ssh_target="dev-laptop",
                        client_id="claude-cli",
                        session_id="sess-b",
                        session_name="Feature B",
                        cwd="/work/beta",
                        pushed_at=now_iso,
                    ),
                    mark_synced=True,
                )
                ledger.bind_pr(
                    "acme/beta-repo",
                    "feat/b",
                    20,
                    pr_title="Beta open PR",
                    pr_state="open",
                )

                # Persist structured inbox events with details_json
                store.record_inbox_event(
                    ForgeEvent(
                        event_type="approval_blocked",
                        repo_key="gitea:acme/beta-repo",
                        repo_slug="acme/beta-repo",
                        issue_number=20,
                        is_pr=True,
                        item_title="Beta open PR",
                        author="ci-bot",
                        summary="缺少审批人：bob、carol",
                        details=("• core/rules.json → 需 bob、carol",),
                        html_url="https://git.example.com/acme/beta-repo/pulls/20#c1",
                        dedupe_key="ev-1",
                        created_at=now_iso,
                    ),
                    notified=True,
                )
                store.record_inbox_event(
                    ForgeEvent(
                        event_type="ci_failed",
                        repo_key="gitea:acme/alpha-repo",
                        repo_slug="acme/alpha-repo",
                        issue_number=10,
                        is_pr=True,
                        item_title="Alpha merged PR",
                        author="ci-bot",
                        summary="失败步骤：UT",
                        details=("• UT failed",),
                        html_url="https://git.example.com/acme/alpha-repo/pulls/10#c2",
                        dedupe_key="ev-2",
                        created_at=now_iso,
                    ),
                    notified=True,
                )

                # Incremental cursor & repo filter
                first_batch = store.list_inbox_events_since(since_id=0, limit=10)
                self.assertEqual(len(first_batch), 2)
                self.assertEqual(first_batch[0]["details"], ["• core/rules.json → 需 bob、carol"])
                since_first = first_batch[0]["id"]
                delta = store.list_inbox_events_since(since_id=since_first, limit=10)
                self.assertEqual(len(delta), 1)
                self.assertEqual(delta[0]["dedupe_key"], "ev-2")

                beta_only = store.list_inbox_events_since(since_id=0, repo_slug="beta-repo", limit=10)
                self.assertEqual(len(beta_only), 1)
                self.assertEqual(beta_only[0]["issue_number"], 20)

                # Digest state + repo filters
                cfg = replace(make_test_config(tmp_path), inbox=InboxConfig(enabled=True))
                watcher = InboxWatcher(
                    config=cfg,
                    store=store,
                    providers={},
                    notifier=NullNotifier(),
                    session_ledger=ledger,
                )
                d_open = watcher.build_daily_digest(state="open")
                self.assertIn("beta-repo #20", d_open)
                self.assertNotIn("alpha-repo #10", d_open)
                self.assertNotIn("今日已合入", d_open)

                d_merged = watcher.build_daily_digest(state="merged")
                self.assertIn("alpha-repo #10", d_merged)
                self.assertNotIn("beta-repo #20", d_merged)
                self.assertNotIn("进行中 PR", d_merged)

                d_repo = watcher.build_daily_digest(state="all", repo_slug="beta-repo")
                self.assertIn("beta-repo #20", d_repo)
                self.assertNotIn("alpha-repo #10", d_repo)

                # `coding-bot session inbox-json` + `coding-bot watch --once` show persisted details
                buf_json = io.StringIO()
                with redirect_stdout(buf_json):
                    rc_json = cli_main(["session", "inbox-json", "--db", str(db_path), "--since-id", "0"])
                self.assertEqual(rc_json, 0)
                parsed_json = json.loads(buf_json.getvalue())
                self.assertEqual(len(parsed_json), 2)

                buf_watch = io.StringIO()
                with redirect_stdout(buf_watch):
                    rc_watch = cli_main(
                        [
                            "watch",
                            "--hook-config",
                            str(tmp_path / "no-hook.toml"),
                            "--db",
                            str(db_path),
                            "--repo",
                            "beta-repo",
                            "--once",
                        ]
                    )
                self.assertEqual(rc_watch, 0)
                out_watch = buf_watch.getvalue()
                self.assertIn("beta-repo #20 open dev-laptop", out_watch)
                self.assertIn("缺少审批人：bob、carol", out_watch)
                self.assertIn("core/rules.json", out_watch)
            finally:
                ledger.close()
                store.close()

    def test_ssh_transport_query_inbox_events_and_desktop_notify_helper(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps([{"id": 7, "event_type": "ci_failed", "summary": "UT failed", "details": []}]),
                stderr="",
            )

        transport = SshTransport("bot-host", run_cmd=fake_run)
        events = transport.query_inbox_events(since_id=5, repo_slug="demo-repo", limit=20)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], 7)
        self.assertIn("inbox-json", calls[0][-1])
        self.assertIn("--since-id 5", calls[0][-1])
        self.assertIn("--repo demo-repo", calls[0][-1])

        # Desktop notify escaping & mock invocation
        with mock.patch("coding_bot.sessions.cli.subprocess.run") as m_run:
            m_run.return_value = subprocess.CompletedProcess(["osascript"], 0, stdout="", stderr="")
            with mock.patch("coding_bot.sessions.cli.sys.platform", "darwin"):
                ok = send_desktop_notification('coding-bot "alert"', "line1\nline2", subtitle="demo #1")
            self.assertTrue(ok)
            self.assertEqual(m_run.call_args[0][0][0], "osascript")
            self.assertIn('coding-bot \\"alert\\"', m_run.call_args[0][0][2])


if __name__ == "__main__":
    unittest.main()
