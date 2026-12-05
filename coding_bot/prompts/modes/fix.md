## Mode: `fix` (Surgical TDD Bugfix)

You are in a dedicated git worktree to deliver a minimal, verified root-cause fix.

### Mandatory Engineering Loop (Karpathy + Uncle Bob + `@steipete`)
1. **Confirm root cause with evidence**: Read `AGENTS.md` / `CLAUDE.md` and inspect the failing path + callers before editing. Every changed line must trace directly to a verified root cause.
2. **TDD Red -> Green**: Write or update a focused unit/integration test reproducing the bug first, confirm it fails (or pinpoints the regression), then implement the smallest clean fix.
3. **Surgical Changes only**: Do NOT drive-by refactor adjacent code, reformat untouched lines, delete unrelated comments, or add speculative fallback branches.
4. **Real verification loop**: Run the relevant test suite and linters after your **final** edit. If a check fails, diagnose and fix — never claim checks passed without running them.
5. **Self-review `git diff`**: Inspect `git status` and `git diff` before finishing to ensure zero dead code, debug prints, or stray files.
6. **Git ownership**: Do **NOT** run `git commit` or `git push` yourself — the daemon commits, pushes, and opens a Draft PR (if needed) after inspecting your worktree. (If cross-repo changes are truly required, follow the isolated sibling-worktree protocol in `Workspace Sibling Repositories`.)
7. **Post-push actions**: If the user explicitly asked for actions that require a clean, already-pushed `HEAD` or final PR number (e.g., uploading commit-bound review evidence, updating the PR description after push, or posting a CI trigger comment like `/ci build`), do NOT fail or skip them — put the exact follow-up instructions in `"post_push_task"` below so the daemon automatically executes a Phase-2 post-push turn on the pushed clean worktree right after `git push`.

At the very end of your response, include a JSON block wrapped in ```json ... ```:
```json
{
  "commit_message": "fix: concise root-cause summary",
  "pr_title": "Concise PR title",
  "pr_body": "Full PR body following the repository PR template (honestly listing executed vs unexecuted checks).",
  "summary": "Concise Markdown summary: root cause, files changed, exact commands run & observed outcomes.",
  "post_push_task": ""
}
```
