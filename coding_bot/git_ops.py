"""Isolated bare-mirror / local-repo git worktree management and branch protection."""

from __future__ import annotations

import contextlib
import fnmatch
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

from coding_bot.workspace import WorkspaceRepo


class GitOpsError(RuntimeError):
    """Raised when a git operation or branch protection check fails."""


def is_protected_branch(branch: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """Return True if `branch` matches any protected branch glob pattern."""
    clean = branch.removeprefix("refs/heads/")
    return any(fnmatch.fnmatch(clean, pat) for pat in patterns)


def _safe_key(repo_key: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", repo_key)


@contextlib.contextmanager
def _git_askpass_env(token: str) -> Iterator[dict[str, str]]:
    """Create a temporary GIT_ASKPASS script so tokens never appear in argv/logs."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not token:
        yield env
        return

    fd, script_path = tempfile.mkstemp(prefix="coding-bot-askpass-", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/sh\n"
                'case "$1" in\n'
                '  *Username*) printf "%s\\n" "x-access-token" ;;\n'
                '  *) printf "%s\\n" "$CODING_BOT_GIT_TOKEN" ;;\n'
                "esac\n"
            )
        os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        env["GIT_ASKPASS"] = script_path
        env["CODING_BOT_GIT_TOKEN"] = token
        yield env
    finally:
        with contextlib.suppress(OSError):
            os.unlink(script_path)


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    token: str = "",
    timeout_sec: int = 180,
) -> subprocess.CompletedProcess[str]:
    with _git_askpass_env(token) as env:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(cwd) if cwd else None,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitOpsError(f"git {' '.join(args)} timed out after {timeout_sec}s") from exc
    if proc.returncode != 0:
        raise GitOpsError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc


class GitWorkspaceManager:
    """Manages per-repo bare mirrors (or existing local repos) and temporary worktrees."""

    def __init__(self, work_root: Path, *, clone_timeout_sec: int = 1200) -> None:
        self.work_root = Path(work_root).expanduser()
        self.clone_timeout_sec = clone_timeout_sec
        self.repos_dir = self.work_root / "repos"
        self.worktrees_dir = self.work_root / "worktrees"
        self.repos_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self._local_repos: dict[str, Path] = {}

    def mirror_path(self, repo_key: str) -> Path:
        return self.repos_dir / f"{_safe_key(repo_key)}.git"

    @staticmethod
    def _is_valid_bare_mirror(mirror: Path) -> bool:
        if not mirror.is_dir():
            return False
        try:
            proc = _run_git(["rev-parse", "--is-bare-repository"], cwd=mirror, timeout_sec=30)
            return proc.stdout.strip() == "true"
        except GitOpsError:
            return False

    def ensure_local_repo(self, repo_key: str, local_path: Path, clone_url: str, token: str) -> Path:
        """Validate an existing local git repo and fetch remote heads into refs/remotes/coding-bot/*."""
        repo_dir = Path(local_path).expanduser()
        if not repo_dir.is_dir():
            raise GitOpsError(f"Configured local_path does not exist: {repo_dir}")
        _run_git(["rev-parse", "--git-dir"], cwd=repo_dir, timeout_sec=30)
        self._local_repos[repo_key] = repo_dir
        remote_target = clone_url or "origin"
        _run_git(
            ["fetch", "--prune", remote_target, "+refs/heads/*:refs/remotes/coding-bot/*"],
            cwd=repo_dir,
            token=token,
            timeout_sec=self.clone_timeout_sec,
        )
        return repo_dir

    def ensure_mirror(self, repo_key: str, clone_url: str, token: str) -> Path:
        mirror = self.mirror_path(repo_key)
        if mirror.exists() and not self._is_valid_bare_mirror(mirror):
            shutil.rmtree(mirror, ignore_errors=True)

        if not mirror.exists():
            tmp_mirror = mirror.with_name(f"{mirror.name}.tmp")
            if tmp_mirror.exists():
                shutil.rmtree(tmp_mirror, ignore_errors=True)
            try:
                _run_git(
                    ["clone", "--bare", clone_url, str(tmp_mirror)],
                    token=token,
                    timeout_sec=self.clone_timeout_sec,
                )
                tmp_mirror.rename(mirror)
            except Exception:
                shutil.rmtree(tmp_mirror, ignore_errors=True)
                raise
        else:
            _run_git(
                ["remote", "set-url", "origin", clone_url],
                cwd=mirror,
                token=token,
            )
            _run_git(
                ["fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"],
                cwd=mirror,
                token=token,
                timeout_sec=self.clone_timeout_sec,
            )
        return mirror

    def prepare_worktree(
        self,
        *,
        repo_key: str,
        clone_url: str,
        token: str,
        target_ref: str,
        job_id: str,
        create_branch: str | None = None,
        fetch_refs: tuple[str, ...] = (),
        local_path: Path | None = None,
    ) -> Path:
        """Fetch target ref into the mirror or local repo and create an isolated worktree."""
        if local_path is not None:
            repo_dir = self.ensure_local_repo(repo_key, local_path, clone_url, token)
            fetch_source = clone_url or "origin"
        else:
            repo_dir = self.ensure_mirror(repo_key, clone_url, token)
            fetch_source = "origin"

        for refspec in fetch_refs:
            _run_git(
                ["fetch", fetch_source, refspec],
                cwd=repo_dir,
                token=token,
                timeout_sec=self.clone_timeout_sec,
            )

        wt_path = self.worktrees_dir / _safe_key(job_id)
        if wt_path.exists():
            self.cleanup_worktree(repo_key, wt_path, local_path=local_path)

        if create_branch and local_path is None:
            _run_git(
                ["worktree", "add", "-B", create_branch, str(wt_path), target_ref],
                cwd=repo_dir,
                token=token,
            )
        else:
            # Always detach for local_path repos so we never lock or overwrite user's local branches.
            _run_git(
                ["worktree", "add", "--detach", str(wt_path), target_ref],
                cwd=repo_dir,
                token=token,
            )
        return wt_path

    def cleanup_worktree(
        self,
        repo_key: str,
        worktree_path: Path,
        *,
        local_path: Path | None = None,
    ) -> None:
        if local_path is not None:
            repo_dir = Path(local_path).expanduser()
        else:
            repo_dir = self._local_repos.get(repo_key) or self.mirror_path(repo_key)
        if repo_dir.exists():
            with contextlib.suppress(GitOpsError):
                _run_git(["worktree", "remove", "--force", str(worktree_path)], cwd=repo_dir)
            with contextlib.suppress(GitOpsError):
                _run_git(["worktree", "prune"], cwd=repo_dir)
        shutil.rmtree(worktree_path, ignore_errors=True)

    @staticmethod
    def cleanup_extra_worktrees(
        extra_wt_root: Path,
        workspace_repos: list[WorkspaceRepo],
    ) -> None:
        """Remove any dynamic cross-repo worktrees created under `extra_wt_root`."""
        if not extra_wt_root.exists():
            return
        by_name = {r.name: r.path for r in workspace_repos}
        try:
            children = list(extra_wt_root.iterdir())
        except OSError:
            children = []
        for child in children:
            repo_dir = by_name.get(child.name)
            if repo_dir and repo_dir.exists():
                with contextlib.suppress(GitOpsError):
                    _run_git(["worktree", "remove", "--force", str(child)], cwd=repo_dir)
                with contextlib.suppress(GitOpsError):
                    _run_git(["worktree", "prune"], cwd=repo_dir)
        shutil.rmtree(extra_wt_root, ignore_errors=True)

    @staticmethod
    def delete_ref(repo_dir: Path, ref_name: str) -> bool:
        """Delete a git ref best-effort (used by lifecycle GC)."""
        if not repo_dir.exists():
            return False
        try:
            _run_git(["update-ref", "-d", ref_name], cwd=repo_dir, timeout_sec=30)
            return True
        except GitOpsError:
            return False

    @staticmethod
    def prune_worktrees(repo_dir: Path) -> None:
        """Run `git worktree prune` best-effort on a repository."""
        if repo_dir.exists():
            with contextlib.suppress(GitOpsError):
                _run_git(["worktree", "prune"], cwd=repo_dir, timeout_sec=30)

    @staticmethod
    def get_diff(
        worktree_path: Path,
        base_ref: str,
        head_ref: str,
        max_bytes: int = 120_000,
    ) -> str:
        proc = _run_git(["diff", f"{base_ref}...{head_ref}"], cwd=worktree_path)
        raw = proc.stdout
        encoded = raw.encode("utf-8", errors="replace")
        if len(encoded) <= max_bytes:
            return raw
        truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
        return (
            f"{truncated}\n\n"
            f"... [diff truncated at {max_bytes} bytes; total {len(encoded)} bytes. "
            "Use file read / git diff commands on specific paths if needed.]\n"
        )

    @staticmethod
    def get_changed_files(worktree_path: Path, base_ref: str, head_ref: str) -> list[str]:
        proc = _run_git(["diff", "--name-only", f"{base_ref}...{head_ref}"], cwd=worktree_path)
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    @staticmethod
    def has_uncommitted_changes(worktree_path: Path) -> bool:
        proc = _run_git(["status", "--porcelain"], cwd=worktree_path)
        return bool(proc.stdout.strip())

    @staticmethod
    def save_patch(worktree_path: Path, patch_path: Path) -> bool:
        """Export uncommitted changes (including untracked files) to `patch_path` before cleanup."""
        try:
            status = _run_git(["status", "--porcelain"], cwd=worktree_path, timeout_sec=30)
            if not status.stdout.strip():
                return False
            # Mark untracked files with intent-to-add so `git diff HEAD` captures them cleanly.
            _run_git(["add", "-N", "."], cwd=worktree_path, timeout_sec=30)
            diff_proc = _run_git(["diff", "HEAD"], cwd=worktree_path, timeout_sec=60)
            if not diff_proc.stdout.strip():
                return False
            patch_path.parent.mkdir(parents=True, exist_ok=True)
            patch_path.write_text(diff_proc.stdout, encoding="utf-8")
            return True
        except (GitOpsError, OSError):
            return False

    @staticmethod
    def detect_default_branch(repo_dir: Path, fallback: str = "main") -> str:
        """Detect `origin`'s default branch from local git metadata (e.g. `main`/`master`)."""
        try:
            proc = _run_git(
                ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                cwd=repo_dir,
                timeout_sec=10,
            )
            ref = proc.stdout.strip()
            if ref.startswith("origin/"):
                branch = ref.removeprefix("origin/").strip()
                if branch:
                    return branch
        except GitOpsError:
            pass
        return fallback

    @staticmethod
    def commit_and_push(
        *,
        worktree_path: Path,
        branch: str,
        commit_message: str,
        token: str,
        protected_patterns: tuple[str, ...] | list[str],
        clone_url: str | None = None,
    ) -> str:
        """Stage, commit, and push changes to `branch`, refusing protected branches."""
        clean_branch = branch.removeprefix("refs/heads/")
        if is_protected_branch(clean_branch, protected_patterns):
            raise GitOpsError(
                f"Refusing to push to protected branch '{clean_branch}' "
                f"(matched {list(protected_patterns)})"
            )

        _run_git(["add", "-A"], cwd=worktree_path)
        status = _run_git(["status", "--porcelain"], cwd=worktree_path)
        if not status.stdout.strip():
            raise GitOpsError("No changes to commit.")

        _run_git(["commit", "-m", commit_message], cwd=worktree_path)
        sha_proc = _run_git(["rev-parse", "HEAD"], cwd=worktree_path)
        commit_sha = sha_proc.stdout.strip()

        remote_target = clone_url or "origin"
        _run_git(
            ["push", remote_target, f"HEAD:refs/heads/{clean_branch}"],
            cwd=worktree_path,
            token=token,
            timeout_sec=180,
        )
        return commit_sha
