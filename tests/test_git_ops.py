"""Tests for GitWorkspaceManager atomic bare cloning and mirror recovery."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coding_bot.git_ops import GitOpsError, GitWorkspaceManager


class GitOpsTests(unittest.TestCase):
    def _create_source_repo(self, base: Path) -> Path:
        src = base / "upstream"
        src.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=src, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=src, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=src, check=True)
        (src / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=src, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=src, check=True, capture_output=True)
        return src

    def test_ensure_mirror_atomic_clone_and_corrupt_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = self._create_source_repo(root)
            mgr = GitWorkspaceManager(root / "work", clone_timeout_sec=60)

            # Seed an invalid/corrupted mirror directory first
            mirror = mgr.mirror_path("gitea:org/repo")
            mirror.mkdir(parents=True)
            (mirror / "broken").write_text("partial", encoding="utf-8")

            result = mgr.ensure_mirror("gitea:org/repo", str(src), "")
            self.assertEqual(result, mirror)
            self.assertTrue(mgr._is_valid_bare_mirror(mirror))
            self.assertFalse((mirror.parent / f"{mirror.name}.tmp").exists())

    def test_failed_clone_cleans_up_tmp_and_leaves_no_partial_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = GitWorkspaceManager(root / "work", clone_timeout_sec=1)

            def fake_timeout(*args, **kwargs):
                # Simulate partial directory created before timeout
                cmd = args[0]
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)

            with mock.patch("coding_bot.git_ops.subprocess.run", side_effect=fake_timeout):
                with self.assertRaises(GitOpsError) as ctx:
                    mgr.ensure_mirror("gitea:org/repo", "https://example.com/org/repo.git", "")

            self.assertIn("timed out", str(ctx.exception))
            mirror = mgr.mirror_path("gitea:org/repo")
            self.assertFalse(mirror.exists())
            self.assertFalse((mirror.parent / f"{mirror.name}.tmp").exists())

    def test_local_path_reuses_repo_with_isolated_worktree_and_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create a bare remote repository with main + feature branches
            remote = root / "remote.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)

            seed = self._create_source_repo(root)
            subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=seed, check=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "feature-x"], cwd=seed, check=True, capture_output=True)
            (seed / "feat.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "feat.txt"], cwd=seed, check=True)
            subprocess.run(["git", "commit", "-m", "feat v1"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "feature-x"], cwd=seed, check=True, capture_output=True)

            # Simulate user's local checkout on feature-x with uncommitted dirty changes
            local_repo = root / "local_work"
            subprocess.run(["git", "clone", "-b", "feature-x", str(remote), str(local_repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=local_repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=local_repo, check=True)
            (local_repo / "dirty.txt").write_text("my wip\n", encoding="utf-8")

            mgr = GitWorkspaceManager(root / "bot_work", clone_timeout_sec=60)
            wt = mgr.prepare_worktree(
                repo_key="gitea:org/repo",
                clone_url=str(remote),
                token="",
                target_ref="refs/remotes/coding-bot/feature-x",
                job_id="job-local-1",
                create_branch="feature-x",
                local_path=local_repo,
            )

            # No bare mirror created under bot_work/repos
            self.assertFalse(mgr.mirror_path("gitea:org/repo").exists())
            # Worktree does not see user's uncommitted file
            self.assertFalse((wt / "dirty.txt").exists())
            self.assertEqual((wt / "feat.txt").read_text(encoding="utf-8"), "v1\n")

            # Make a change in worktree and push to feature-x even while user has feature-x checked out
            (wt / "feat.txt").write_text("v2\n", encoding="utf-8")
            sha = mgr.commit_and_push(
                worktree_path=wt,
                branch="feature-x",
                commit_message="fix: update feat",
                token="",
                protected_patterns=("main",),
                clone_url=str(remote),
            )
            self.assertTrue(len(sha) >= 12)

            # Verify remote feature-x moved to the new commit
            remote_head = subprocess.run(
                ["git", "rev-parse", "refs/heads/feature-x"],
                cwd=remote,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(remote_head, sha)

            # Cleanup leaves user's local_repo dirty file & checked-out branch completely untouched
            mgr.cleanup_worktree("gitea:org/repo", wt)
            self.assertFalse(wt.exists())
            self.assertEqual((local_repo / "dirty.txt").read_text(encoding="utf-8"), "my wip\n")
            cur_branch = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=local_repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(cur_branch, "feature-x")

    def test_save_patch_captures_modified_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._create_source_repo(root)
            (repo / "README.md").write_text("updated\n", encoding="utf-8")
            (repo / "new_file.py").write_text("print('new')\n", encoding="utf-8")

            patch_file = root / "patches" / "job-1.patch"
            saved = GitWorkspaceManager.save_patch(repo, patch_file)
            self.assertTrue(saved)
            text = patch_file.read_text(encoding="utf-8")
            self.assertIn("updated", text)
            self.assertIn("new_file.py", text)


if __name__ == "__main__":
    unittest.main()
