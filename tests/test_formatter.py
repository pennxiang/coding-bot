"""Tests for review rendering, confidence filtering, custom formatter, and PR validation."""

from __future__ import annotations

import sys
import unittest

from coding_bot.formatter import (
    extract_json_block,
    render_review_comment,
    validate_pr_body_against_template,
)


class FormatterTests(unittest.TestCase):
    def test_extract_json_block_from_fenced_markdown(self) -> None:
        raw = 'Some analysis\n```json\n{"verdict": "approve", "findings": []}\n```\n'
        parsed = extract_json_block(raw)
        assert parsed is not None
        self.assertEqual(parsed["verdict"], "approve")

    def test_confidence_filtering_grouping_and_metadata(self) -> None:
        data = {
            "verdict": "approve",
            "summary": "Looks mostly solid.",
            "findings": [
                {
                    "severity": "critical",
                    "category": "security",
                    "file": "a.py",
                    "lines": "10-12",
                    "confidence": 95,
                    "title": "Token leak",
                    "problem": "Prints token",
                    "impact": "Credential exposure",
                    "suggestion": "Redact",
                    "security": True,
                },
                {
                    "severity": "required",
                    "category": "quality",
                    "file": "b.py",
                    "lines": "5",
                    "confidence": 55,
                    "title": "Low confidence nit",
                    "problem": "Maybe unused",
                    "impact": "None",
                    "suggestion": "Check",
                    "security": False,
                },
                {
                    "severity": "optional",
                    "category": "quality",
                    "file": "c.py",
                    "lines": "8",
                    "confidence": 85,
                    "title": "Extract helper",
                    "suggestion": "Split helper",
                },
            ],
            "test_gaps": ["Missing negative test"],
        }
        rendered = render_review_comment(
            marker="<!-- coding-bot -->",
            review_data=data,
            raw_text="",
            meta={
                "backend": "agy",
                "model_id": "gemini-4-neon",
                "effort": "high",
                "mode": "review (deep)",
                "range": "aaaa1111..bbbb2222",
                "elapsed_sec": 12.3,
                "lenses": ["correctness", "security"],
            },
            confidence_threshold=80,
        )
        self.assertIn("Request Changes", rendered)
        self.assertIn("Token leak", rendered)
        self.assertNotIn("Low confidence nit", rendered)
        self.assertIn("filtered 1 low-confidence <80", rendered)
        self.assertIn("aaaa1111..bbbb2222", rendered)
        self.assertIn("Extract helper", rendered)

    def test_custom_formatter_cmd_hook(self) -> None:
        cmd = f'{sys.executable} -c "import sys, json; d = json.load(sys.stdin); print(\'CUSTOM:\' + d[\'meta\'][\'backend\'])"'
        out = render_review_comment(
            marker="<!-- coding-bot -->",
            review_data={"verdict": "approve", "findings": []},
            raw_text="",
            meta={"backend": "codex", "model_id": "gpt-5", "effort": "high", "mode": "review"},
            custom_formatter_cmd=cmd,
        )
        self.assertIn("<!-- coding-bot -->", out)
        self.assertIn("CUSTOM:codex", out)

    def test_validate_pr_body_against_template(self) -> None:
        tpl = "## 摘要\n\n## 验证\n"
        warnings = validate_pr_body_against_template("## 摘要\nDone\n- TBD\n", tpl)
        self.assertEqual(len(warnings), 2)
        self.assertEqual(
            validate_pr_body_against_template("## 摘要\nDone\n## 验证\n- pytest ok\n", tpl),
            [],
        )


if __name__ == "__main__":
    unittest.main()
