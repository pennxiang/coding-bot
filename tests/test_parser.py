"""Tests for comment filtering, trigger parsing, backend/model/effort/mode resolution."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_bot.models import Comment
from coding_bot.parser import CommandParseError, DEFAULT_REVIEW_LENSES, parse_comment
from tests.helpers import make_test_config


class ParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = make_test_config(Path(self._tmp.name))
        self.repo = self.cfg.repos[0]
        self.provider = self.cfg.providers["gitea"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _comment(self, body: str, author: str = "alice") -> Comment:
        return Comment(
            id="1",
            author=author,
            body=body,
            created_at="2026-12-03T00:00:00Z",
            updated_at="2026-12-03T00:00:00Z",
            issue_number=42,
        )

    def test_ignores_non_whitelisted_user(self) -> None:
        res = parse_comment(
            self._comment("@coding-bot review", author="teammate"),
            self.cfg,
            self.repo,
            self.provider,
        )
        self.assertIsNone(res)

    def test_ignores_bot_marker_loop(self) -> None:
        # Bot reply marker must be ignored to prevent self-reply loops.
        self.assertIsNone(
            parse_comment(
                self._comment("@coding-bot review\n<!-- coding-bot -->"),
                self.cfg,
                self.repo,
                self.provider,
            )
        )
        self.assertIsNone(
            parse_comment(
                self._comment("@coding-bot review\n<!-- coding-bot -->"),
                self.cfg,
                self.repo,
                self.provider,
            )
        )

    def test_ignores_trigger_not_on_first_line(self) -> None:
        res = parse_comment(
            self._comment("LGTM\n@coding-bot review"),
            self.cfg,
            self.repo,
            self.provider,
        )
        self.assertIsNone(res)

    def test_parses_agy_model_alias_effort_and_review(self) -> None:
        res = parse_comment(
            self._comment("@coding-bot agy neon high review 重点看锁"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert res is not None
        self.assertEqual(res.backend, "agy")
        self.assertEqual(res.model_alias, "neon")
        self.assertEqual(res.model_id, "gemini-4-neon")
        self.assertEqual(res.effort, "high")
        self.assertEqual(res.mode, "review")
        self.assertFalse(res.deep)
        self.assertEqual(res.lenses, DEFAULT_REVIEW_LENSES)
        self.assertEqual(res.instruction, "重点看锁")

    def test_parses_assistant_case_insensitive_codex_fix(self) -> None:
        res = parse_comment(
            self._comment("@ASSISTANT codex high fix 修一下竞态"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert res is not None
        self.assertEqual(res.backend, "codex")
        self.assertEqual(res.model_id, "gpt-5")
        self.assertEqual(res.effort, "high")
        self.assertEqual(res.mode, "fix")
        self.assertEqual(res.instruction, "修一下竞态")

    def test_parses_review_deep_and_specific_lenses(self) -> None:
        deep_res = parse_comment(
            self._comment("@coding-bot review deep"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert deep_res is not None
        self.assertEqual(deep_res.mode, "review")
        self.assertTrue(deep_res.deep)

        lens_res = parse_comment(
            self._comment("@coding-bot review security perf"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert lens_res is not None
        self.assertEqual(lens_res.lenses, ("security", "performance"))

    def test_parses_debug_plan_dev_do_ask_and_controls(self) -> None:
        for text, exp_mode, exp_ctrl in [
            ("@coding-bot debug 为什么 panic？", "debug", False),
            ("@coding-bot plan 拆解下任务", "plan", False),
            ("@coding-bot dev 实现分页", "dev", False),
            ("@coding-bot do 实现分页", "dev", False),
            ("@coding-bot 这个 PR 改了啥？", "ask", False),
            ("@coding-bot status", "status", True),
            ("@coding-bot cancel", "cancel", True),
            ("@coding-bot help", "help", True),
        ]:
            res = parse_comment(self._comment(text), self.cfg, self.repo, self.provider)
            assert res is not None, text
            self.assertEqual(res.mode, exp_mode)
            self.assertEqual(res.is_control, exp_ctrl)

    def test_unknown_model_after_explicit_backend_fails_fast(self) -> None:
        with self.assertRaises(CommandParseError):
            parse_comment(
                self._comment("@coding-bot agy badmodel high review"),
                self.cfg,
                self.repo,
                self.provider,
            )

    def test_parses_permission_modifiers_yolo_unsafe_and_safe(self) -> None:
        yolo_res = parse_comment(
            self._comment("@coding-bot yolo debug 跑一下复现脚本"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert yolo_res is not None
        self.assertEqual(yolo_res.mode, "debug")
        self.assertTrue(yolo_res.skip_permissions)
        self.assertEqual(yolo_res.instruction, "跑一下复现脚本")

        safe_res = parse_comment(
            self._comment("@coding-bot fix safe 修这个 bug"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert safe_res is not None
        self.assertEqual(safe_res.mode, "fix")
        self.assertFalse(safe_res.skip_permissions)
        self.assertEqual(safe_res.instruction, "修这个 bug")

        default_res = parse_comment(
            self._comment("@coding-bot dev 实现一下"),
            self.cfg,
            self.repo,
            self.provider,
        )
        assert default_res is not None
        self.assertIsNone(default_res.skip_permissions)


if __name__ == "__main__":
    unittest.main()
