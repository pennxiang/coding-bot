"""Dynamic workspace repository discovery for cross-repo analysis and isolated edits."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkspaceRepo:
    """A local git repository discovered under configured workspace_roots."""

    name: str
    path: Path
    remote_url: str = ""


def _read_origin_url(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def discover_workspace_repos(
    workspace_roots: tuple[Path, ...] | list[Path],
    *,
    exclude_paths: set[Path] | None = None,
) -> list[WorkspaceRepo]:
    """Scan immediate child directories of `workspace_roots` for sibling git repositories."""
    excluded = {p.resolve() for p in (exclude_paths or set())}
    seen_paths: set[Path] = set()
    discovered: list[WorkspaceRepo] = []

    for root_raw in workspace_roots:
        root = Path(root_raw).expanduser()
        try:
            if not root.is_dir():
                continue
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        for child in children:
            if child.name.startswith("."):
                continue
            try:
                if not child.is_dir():
                    continue
                resolved = child.resolve()
                if resolved in excluded or resolved in seen_paths:
                    continue
                if not (child / ".git").exists():
                    continue
            except OSError:
                continue

            seen_paths.add(resolved)
            discovered.append(
                WorkspaceRepo(
                    name=child.name,
                    path=resolved,
                    remote_url=_read_origin_url(resolved),
                )
            )

    discovered.sort(key=lambda r: r.name.lower())
    return discovered


def format_workspace_catalog(
    repos: list[WorkspaceRepo],
    *,
    write_mode: bool = False,
    extra_wt_root: Path | None = None,
) -> str:
    """Format discovered sibling repositories and cross-repo rules for prompt injection."""
    if not repos:
        return ""

    lines = [
        "## Workspace Sibling Repositories",
        "The following sibling repositories exist locally on this machine and are mounted read-only via `--add-dir`.",
        "You may inspect them freely whenever an Issue/PR spans multiple repositories (e.g., client/bridge/CI/downstream repos).",
        "",
    ]
    for repo in repos:
        remote_part = f" (remote: `{repo.remote_url}`)" if repo.remote_url else ""
        lines.append(f"- `{repo.name}`: `{repo.path}`{remote_part}")

    lines.extend(
        [
            "",
            "**Cross-repo rules (Mandatory)**:",
            "- Treat all paths listed above as **live developer checkouts — NEVER modify, stage, or commit files directly inside them**.",
            "- When citing files from a sibling repository, prefix the path with the repo name in backticks (e.g., `` `sibling-repo/src/client.ts:42` ``).",
        ]
    )

    if write_mode and extra_wt_root is not None:
        lines.extend(
            [
                f"- If completing this task genuinely requires code edits in a sibling repository `<name>`, first create an isolated detached worktree under `{extra_wt_root}`:",
                f"  `git -C <sibling_path> worktree add --detach {extra_wt_root}/<name> HEAD`",
                f"  Make all sibling edits **only** inside `{extra_wt_root}/<name>` and do NOT run `git commit` or `git push` — the daemon will commit, push, and open a linked Draft PR if that repository is configured.",
            ]
        )

    return "\n".join(lines)
