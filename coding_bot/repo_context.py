"""Repository conventions and PR template discovery (including index templates)."""

from __future__ import annotations

import re
from pathlib import Path

from coding_bot.models import RepoContext

_RULE_CANDIDATES = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md")
_PR_TEMPLATE_CANDIDATES = (
    ".gitea/PULL_REQUEST_TEMPLATE.md",
    ".gitea/pull_request_template.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/pull_request_template.md",
    "docs/pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md",
)
_PR_TEMPLATE_DIRS = (
    ".gitea/PULL_REQUEST_TEMPLATE",
    ".github/PULL_REQUEST_TEMPLATE",
)
_MD_REF_RE = re.compile(r"([A-Za-z0-9_./-]+\.md)\b")


def _read_bounded(path: Path, max_chars: int) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n\n... [truncated at {max_chars} chars]"


def _safe_resolve_under_root(root: Path, rel_path: str) -> Path | None:
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def load_repo_context(
    worktree_path: Path,
    explicit_pr_templates: tuple[str, ...] | list[str] | None = None,
    touched_files: list[str] | None = None,
    max_file_chars: int = 12_000,
) -> RepoContext:
    """Discover repo rules (AGENTS.md/CLAUDE.md) and PR templates inside worktree."""
    root = Path(worktree_path).resolve()
    rule_files: dict[str, str] = {}

    for rel in _RULE_CANDIDATES:
        p = _safe_resolve_under_root(root, rel)
        if p is not None:
            rule_files[rel] = _read_bounded(p, max_file_chars)

    if touched_files:
        seen_dirs: set[Path] = {root}
        for tf in touched_files:
            cur = (root / tf).resolve().parent
            while cur != root.parent:
                try:
                    cur.relative_to(root)
                except ValueError:
                    break
                if cur in seen_dirs:
                    break
                seen_dirs.add(cur)
                local_agents = cur / "AGENTS.md"
                if local_agents.is_file():
                    rel_key = str(local_agents.relative_to(root))
                    rule_files[rel_key] = _read_bounded(local_agents, max_file_chars)
                if cur == root:
                    break
                cur = cur.parent

    pr_templates: dict[str, str] = {}
    index_template_path: str | None = None

    def _add_template(rel_str: str) -> Path | None:
        resolved = _safe_resolve_under_root(root, rel_str)
        if resolved is None:
            return None
        rel_key = str(resolved.relative_to(root))
        if rel_key not in pr_templates:
            pr_templates[rel_key] = _read_bounded(resolved, max_file_chars)
        return resolved

    for rel in explicit_pr_templates or ():
        _add_template(rel)

    for rel in _PR_TEMPLATE_CANDIDATES:
        found = _add_template(rel)
        if found is not None and index_template_path is None:
            index_template_path = str(found.relative_to(root))

    for tdir in _PR_TEMPLATE_DIRS:
        dir_path = (root / tdir).resolve()
        try:
            dir_path.relative_to(root)
        except ValueError:
            continue
        if dir_path.is_dir():
            for md_file in sorted(dir_path.glob("*.md")):
                if md_file.is_file():
                    rel_key = str(md_file.relative_to(root))
                    pr_templates.setdefault(rel_key, _read_bounded(md_file, max_file_chars))

    # Expand index-style PR templates (e.g. .gitea/PULL_REQUEST_TEMPLATE.md pointing to docs/.../*.md).
    initial_templates = list(pr_templates.items())
    for _, content in initial_templates:
        for ref in _MD_REF_RE.findall(content):
            if ref.startswith(("http://", "https://", "/")):
                continue
            _add_template(ref)

    return RepoContext(
        rule_files=rule_files,
        pr_templates=pr_templates,
        index_template_path=index_template_path,
    )
