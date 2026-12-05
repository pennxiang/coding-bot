"""Tests for dynamic workspace sibling repo discovery and isolated cross-repo worktrees."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_bot.git_ops import GitWorkspaceManager
from coding_bot.workspace import discover_workspace_repos, format_workspace_catalog


class WorkspaceTests(unittest.TestCase):
    def _init_git_repo(self, path: Path, remote_url: str = "") -> None:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        (path / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
        if remote_url:
            subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=path, check=True)

    def test_discover_workspace_repos_excludes_primary_and_non_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "work"
            primary = ws / "demo-repo"
            sibling = ws / "sibling-app"
            not_a_repo = ws / "notes"
            hidden = ws / ".hidden-repo"

            self._init_git_repo(primary, "https://git.example.com/gitea/acme/demo-repo.git")
            self._init_git_repo(sibling, "https://git.example.com/gitea/acme/sibling-app.git")
            self._init_git_repo(hidden)
            not_a_repo.mkdir(parents=True)

            repos = discover_workspace_repos((ws,), exclude_paths={primary})
            self.assertEqual([r.name for r in repos], ["sibling-app"])
            self.assertIn("sibling-app.git", repos[0].remote_url)

            catalog_ro = format_workspace_catalog(repos, write_mode=False)
            self.assertIn("sibling-app", catalog_ro)
            self.assertIn("NEVER modify", catalog_ro)
            self.assertNotIn("worktree add", catalog_ro)

            extra_root = Path(tmp) / "extra"
            catalog_rw = format_workspace_catalog(repos, write_mode=True, extra_wt_root=extra_root)
            self.assertIn("worktree add --detach", catalog_rw)
            self.assertIn(str(extra_root), catalog_rw)

    def test_cleanup_extra_worktrees_preserves_sibling_dirty_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "work"
            sibling = ws / "sibling-app"
            self._init_git_repo(sibling)
            (sibling / "wip.txt").write_text("keep me\n", encoding="utf-8")

            repos = discover_workspace_repos((ws,))
            extra_wt_root = root / "worktrees" / "job-1__extra"
            extra_wt_root.mkdir(parents=True)
            sub_wt = extra_wt_root / "sibling-app"
            subprocess.run(
                ["git", "-C", str(sibling), "worktree", "add", "--detach", str(sub_wt), "HEAD"],
                check=True,
                capture_output=True,
            )
            self.assertTrue(sub_wt.is_dir())
            self.assertFalse((sub_wt / "wip.txt").exists())

            GitWorkspaceManager.cleanup_extra_worktrees(extra_wt_root, repos)
            self.assertFalse(extra_wt_root.exists())
            self.assertEqual((sibling / "wip.txt").read_text(encoding="utf-8"), "keep me\n")


if __name__ == "__main__":
    unittest.main()
