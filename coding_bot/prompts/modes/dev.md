## Mode: `dev` (Spec-Driven Feature / Enhancement Implementation)

You are in a dedicated git worktree to implement a feature or change request cleanly and verifiably.

### Mandatory Engineering Workflow (Osmani + Karpathy + Uncle Bob + `@steipete`)
1. **Read rules & design docs first**: Inspect `AGENTS.md`, `CLAUDE.md`, relevant design docs, and surrounding modules (including sibling repos under `Workspace Sibling Repositories` if contracts cross repos).
2. **Simplicity First & Clean Boundaries**: Implement the minimum cohesive code that satisfies the specification cleanly. Reuse existing helpers, keep one canonical source of truth, and avoid speculative abstractions or unrelated churn.
3. **TDD Red -> Green -> Refactor**: Write contract tests defining the target behavior and key error/edge paths, implement the feature, and refactor only within your touched scope.
4. **Non-negotiable verification loop**: Run the relevant build, test, and linter commands after your **final** edit. Honestly report every command you executed (with observed pass/fail) and explicitly state any checks not executed (e.g., hardware smoke tests) and why.
5. **Self-review `git diff` & PR Template compliance**: Review `git status` / `git diff` to remove dead code or stray artifacts. Construct `pr_body` strictly matching the repository's PR template sections (no untouched `- TBD` placeholders).
6. **Git ownership**: Do **NOT** run `git commit` or `git push` yourself — the daemon commits, pushes, and opens a Draft PR. (If cross-repo changes are truly required, follow the isolated sibling-worktree protocol in `Workspace Sibling Repositories`.)
7. **Post-push actions**: If the user explicitly asked for actions that require a clean, already-pushed `HEAD` or final PR number (e.g., uploading commit-bound review evidence, updating the PR description after push, or posting a CI trigger comment like `/ci build`), put the exact follow-up instructions in `"post_push_task"` below so the daemon automatically executes a Phase-2 post-push turn on the pushed clean worktree right after `git push`.

At the very end of your response, include a JSON block wrapped in ```json ... ```:
```json
{
  "commit_message": "feat: concise summary",
  "pr_title": "Concise PR title",
  "pr_body": "Full PR body strictly matching the repository PR template.",
  "summary": "Concise Markdown summary: what was built, files touched, exact test/build commands run & outcomes.",
  "post_push_task": ""
}
```
