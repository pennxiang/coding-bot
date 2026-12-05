"""Tests for repository rules and PR template (including index template) loading."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_bot.repo_context import load_repo_context


class RepoContextTests(unittest.TestCase):
    def test_discovers_rules_index_templates_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (Path(tmp) / "outside.md").write_text("SECRET", encoding="utf-8")

            (root / "AGENTS.md").write_text("# Root Rules", encoding="utf-8")
            (root / "services" / "auth").mkdir(parents=True)
            (root / "services" / "auth" / "AGENTS.md").write_text("# Auth Rules", encoding="utf-8")

            (root / ".gitea").mkdir()
            (root / ".gitea" / "PULL_REQUEST_TEMPLATE.md").write_text(
                "Templates:\n- feature: `docs/pr/feature.md`\n- escape: `../outside.md`\n",
                encoding="utf-8",
            )
            (root / "docs" / "pr").mkdir(parents=True)
            (root / "docs" / "pr" / "feature.md").write_text(
                "## 摘要\n## 验证\n", encoding="utf-8"
            )

            ctx = load_repo_context(root, touched_files=["services/auth/handler.py"])
            self.assertIn("AGENTS.md", ctx.rule_files)
            self.assertIn("services/auth/AGENTS.md", ctx.rule_files)
            self.assertEqual(ctx.index_template_path, ".gitea/PULL_REQUEST_TEMPLATE.md")
            self.assertIn("docs/pr/feature.md", ctx.pr_templates)
            self.assertNotIn("../outside.md", ctx.pr_templates)


if __name__ == "__main__":
    unittest.main()
