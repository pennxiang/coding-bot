"""Tests for `coding-bot init` and `coding-bot render-plist` CLI commands."""

from __future__ import annotations

import plistlib
import tempfile
import unittest
from pathlib import Path

from coding_bot.cli import main
from coding_bot.config import load_config


class CliTests(unittest.TestCase):
    def test_init_defaults_produces_valid_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "config.toml"
            rc = main(["init", "--defaults", "--output", str(out)])
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())

            cfg = load_config(out)
            self.assertEqual(cfg.general.bot_name, "Coding Bot")
            self.assertIn("@coding-bot", cfg.general.triggers)
            self.assertTrue(cfg.general.skip_permissions_on_write)
            self.assertEqual(cfg.general.session_cleanup, "delete")

            # Refuses overwrite without --force
            rc_dup = main(["init", "--defaults", "--output", str(out)])
            self.assertEqual(rc_dup, 1)

    def test_render_plist_produces_valid_launchd_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            plist_path = Path(tmp) / "com.user.coding-bot.plist"
            self.assertEqual(main(["init", "--defaults", "--output", str(cfg_path)]), 0)
            self.assertEqual(
                main(
                    [
                        "render-plist",
                        "--config",
                        str(cfg_path),
                        "--label",
                        "com.test.coding-bot",
                        "--output",
                        str(plist_path),
                    ]
                ),
                0,
            )
            data = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(data["Label"], "com.test.coding-bot")
            self.assertIn("coding_bot", data["ProgramArguments"])
            self.assertTrue(data["KeepAlive"])


if __name__ == "__main__":
    unittest.main()
