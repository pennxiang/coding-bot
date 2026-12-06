"""Tests for configuration loading and fail-fast validation."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coding_bot.config import ConfigError, ProviderConfig, load_config, resolve_token


class ConfigTests(unittest.TestCase):
    def test_load_example_config_succeeds(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "config.example.toml"
        cfg = load_config(cfg_path)
        self.assertEqual(cfg.general.default_backend, "agy")
        self.assertIn("my_gitea", cfg.providers)
        self.assertEqual(cfg.repos[0].slug, "your-org/your-repo")
        self.assertEqual(cfg.agents["agy"].model_aliases["neno"], "gemini-4-neon")

    def test_missing_provider_fails_fast(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = ["alice"]
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "nonexistent"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_empty_allowed_users_fails_fast(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = []
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_invalid_effort_fails_fast(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "ultra"
work_root = "~/.coding-bot"

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = ["alice"]
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_resolve_token_from_env(self) -> None:
        pcfg = ProviderConfig(
            name="g",
            type="gitea",
            base_url="https://example.com",
            allowed_users=("alice",),
            token_env="CODING_BOT_UNIT_TEST_TOKEN",
        )
        with mock.patch.dict(os.environ, {"CODING_BOT_UNIT_TEST_TOKEN": "secret-pat"}):
            self.assertEqual(resolve_token(pcfg), "secret-pat")

    def test_resolve_token_missing_fails_fast(self) -> None:
        pcfg = ProviderConfig(
            name="g",
            type="gitea",
            base_url="https://example.com",
            allowed_users=("alice",),
            token_env="CODING_BOT_MISSING_TOKEN_XYZ",
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                resolve_token(pcfg)

    def test_tea_login_config_and_token_resolution(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[providers.g]
type = "gitea"
base_url = "https://git.example.com/gitea"
allowed_users = ["alice"]
tea_login = "my-gitea"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "your-org/your-repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            cfg = load_config(p)
            pcfg = cfg.providers["g"]
            self.assertEqual(pcfg.tea_login, "my-gitea")
            self.assertEqual(pcfg.tea_bin, "tea")

        fake_proc = mock.Mock(returncode=0, stdout="username=alice\npassword=tea-tok-123\n", stderr="")
        with mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
            self.assertEqual(resolve_token(pcfg), "tea-tok-123")
            run_mock.assert_called_once()
            args, kwargs = run_mock.call_args
            self.assertEqual(args[0], ["tea", "logins", "helper", "get"])
            self.assertIn("url=https://git.example.com/gitea", kwargs["input"])

    def test_tea_login_rejected_for_github(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[providers.gh]
type = "github"
base_url = "https://api.github.com"
allowed_users = ["alice"]
tea_login = "my-gitea"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "gh"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_repo_local_path_expands_user(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = ["alice"]
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "org/repo"
local_path = "~/work/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            cfg = load_config(p)
            self.assertEqual(cfg.repos[0].local_path, Path("~/work/repo").expanduser())

    def test_general_customization_and_gc_options(self) -> None:
        toml_text = """
[general]
bot_name = "Coding Bot"
triggers = ["@coding-bot", "@bot"]
reply_marker = "<!-- coding-bot -->"
branch_prefix = "custom-bot"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"
workspace_roots = ["~/work"]
prompts_dir = "~/.coding-bot/prompts"
skip_permissions_on_write = false
gc_interval_sec = 300
log_retention_days = 7
session_cleanup = "compact"

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = ["alice"]
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            cfg = load_config(p)
            self.assertEqual(cfg.general.bot_name, "Coding Bot")
            self.assertEqual(cfg.general.branch_prefix, "custom-bot")
            self.assertEqual(cfg.general.workspace_roots, (Path("~/work").expanduser(),))
            self.assertEqual(cfg.general.prompts_dir, Path("~/.coding-bot/prompts").expanduser())
            self.assertFalse(cfg.general.skip_permissions_on_write)
            self.assertEqual(cfg.general.gc_interval_sec, 300)
            self.assertEqual(cfg.general.log_retention_days, 7)
            self.assertEqual(cfg.general.session_cleanup, "compact")

    def test_inbox_config_parsing_and_invalid_regex_fails_fast(self) -> None:
        toml_ok = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[inbox]
enabled = true
poll_interval_sec = 60
watch_users = ["alice"]
ci_pass_settle_sec = 15
max_inline_comments = 4
ci_authors = ["jenkins", "ci-*"]
ignore_authors = ["bot-noise"]
ignore_body_patterns = ["^/ci\\\\b"]

[providers.g]
type = "gitea"
base_url = "https://example.com"
allowed_users = ["alice"]
token_env = "TOK"

[agents.agy]
bin = "agy"
default_model = "neon"

[[repos]]
provider = "g"
slug = "org/repo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_ok, encoding="utf-8")
            cfg = load_config(p)
            assert cfg.inbox is not None
            self.assertTrue(cfg.inbox.enabled)
            self.assertEqual(cfg.inbox.poll_interval_sec, 60)
            self.assertEqual(cfg.inbox.ci_pass_settle_sec, 15)
            self.assertEqual(cfg.inbox.max_inline_comments, 4)
            self.assertEqual(cfg.inbox.ci_authors, ("jenkins", "ci-*"))

            p.write_text(toml_ok.replace('^/ci\\\\b', '[invalid-regex'), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_github_gh_auth_and_api_agent_config_validation(self) -> None:
        toml_text = """
[general]
triggers = ["@coding-bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "openai"
default_effort = "high"
work_root = "~/.coding-bot"

[inbox]
enabled = true
github_global_notifications = true
github_notification_reasons = ["mention", "review_requested"]

[providers.gh]
type = "github"
base_url = "https://api.github.com"
allowed_users = ["alice"]
gh_auth = true
gh_host = "github.com"

[agents.openai]
type = "openai_api"
base_url = "https://api.example.com/v1"
api_key_env = "OPENAI_API_KEY"
default_model = "gpt-4.1"
max_tokens = 4096
max_turns = 20

[agents.openai.extra_headers]
X-Workspace = "demo"

[agents.claude_api]
type = "claude"
bin = "claude"
default_model = "sonnet"
api_key_env = "ANTHROPIC_API_KEY"
base_url = "https://proxy.example.com"

[[repos]]
provider = "gh"
slug = "alice/demo"
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.toml"
            p.write_text(toml_text, encoding="utf-8")
            cfg = load_config(p)
            self.assertTrue(cfg.providers["gh"].gh_auth)
            self.assertEqual(cfg.providers["gh"].gh_host, "github.com")
            assert cfg.inbox is not None
            self.assertTrue(cfg.inbox.github_global_notifications)
            self.assertEqual(cfg.inbox.github_notification_reasons, ("mention", "review_requested"))
            oai = cfg.agents["openai"]
            self.assertTrue(oai.is_api_backend)
            self.assertEqual(oai.effective_type, "openai_api")
            self.assertEqual(oai.max_tokens, 4096)
            self.assertEqual(oai.extra_headers, {"X-Workspace": "demo"})
            self.assertEqual(cfg.agents["claude_api"].effective_type, "claude")

            fake_proc = mock.Mock(returncode=0, stdout="gho_test_token_123\n", stderr="")
            with mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
                self.assertEqual(resolve_token(cfg.providers["gh"]), "gho_test_token_123")
                self.assertEqual(
                    run_mock.call_args[0][0],
                    ["gh", "auth", "token", "--hostname", "github.com"],
                )

            # Remote API backend without api_key_env/keychain fails fast
            bad_toml = toml_text.replace('api_key_env = "OPENAI_API_KEY"', "")
            p.write_text(bad_toml, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)


if __name__ == "__main__":
    unittest.main()
