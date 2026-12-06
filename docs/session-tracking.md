# PR-to-Session Tracking & Cross-Machine Attach

**English** | [简体中文](./zh-CN/session-tracking.md)

Stop babysitting terminal tabs after pushing a PR. `coding-bot session` lets you push, move on to your next task, and jump straight back into the exact origin session only when CI fails or a reviewer requests changes—with **zero LLM calls**, **zero token cost**, and **zero metadata leaked to remote Git repositories**.

---

## 1. How It Works (3-Stage Pipeline)

1. **Capture on `git push` (Universal, Forge-Agnostic)**:
   - A global chained `pre-push` hook (`~/.coding-bot/hooks/pre-push`) detects the active CLI/IDE adapter (`claude-cli`, `claude-ide`, `agy-cli`, `agy-ide`, `codex-cli`, `cursor-ide`, `vscode-ide`, `manual`) from runtime env vars, process ancestry, and local session files.
   - Extracts `session_id` (for resumable CLIs) and a human-readable `session_name` (e.g., Claude `custom-title`/`ai-title`, Agy conversation title, Codex prompt summary, or commit subject for IDEs).
   - **Chaining guarantee**: Always executes any repository-local `.git/hooks/pre-push` (e.g. `husky`, `pre-commit`, or custom push guards) and preserves its exit code.
2. **Local-First Backup + Idempotent Central Sync**:
   - On the central `coding-bot` machine (`--mode local`): writes directly to `~/.coding-bot/state.db` (SQLite WAL).
   - On any other dev machine (`--mode ssh`): writes **locally first** to `~/.coding-bot/local-sessions.db` (`synced_at = NULL`), then pushes to the central machine over SSH with a short timeout (never blocks `git push`).
   - If the central machine is temporarily offline, records stay safely in `local-sessions.db`, queries gracefully fall back to local backup, and pending rows replay idempotently on the next push or `coding-bot session sync`.
3. **Automatic PR Backfill & Alert Enrichment**:
   - At `git push` time, the PR number usually doesn't exist yet—so records are keyed uniquely by `(repo_slug, branch)` in `tracked_branches` with 1:N history in `branch_sessions` (`created_at`, `updated_at`, `push_count`).
   - When `InboxWatcher` polls open PRs, it automatically backfills `pr_number`, `pr_title`, `pr_url`, and enforces `UNIQUE(repo_slug, pr_number)`.
   - When CI fails or a review requests changes, the IM notification card automatically appends the origin host/client/`session_name` and `coding-bot attach <repo>#<pr>`.

---

## 2. Deployment Topologies (All Scenarios)

### Scenario A: Local Host == Bot Host (Single Machine / Central Hub)
You run `coding-bot` on `bot-server` (e.g., an always-on Mac mini or Linux box) and also code directly on it:

```bash
coding-bot install git-hook --label bot-server
```
- Writes `~/.coding-bot/hook.toml` with `report_mode = "local"`.
- Zero SSH overhead; records go directly into `~/.coding-bot/state.db`.

### Scenario B: Non-Bot Dev Laptop → Central Bot Host
You code on `dev-laptop` (e.g., MacBook Air) while `coding-bot` runs 24/7 on `bot-server`:

```bash
# Prerequisite: passwordless SSH aliases configured in ~/.ssh/config on both machines
coding-bot install git-hook --bot-host bot-server --label dev-laptop
```
- Automatically runs **forward SSH check** (`dev-laptop → bot-server: session ping`) and **reverse SSH check** (`bot-server → dev-laptop: ssh true`).
- If either check fails, installation **aborts cleanly without modifying `hook.toml` or Git config** (pass `--allow-one-way` only if you want push tracking without reverse `attach`).

### Scenario C: Remote Linux Dev Machine → Central Bot Host
```bash
coding-bot install git-hook \
  --bot-host bot-server \
  --label dev-linux \
  --ssh-target dev@10.0.0.8
```

### Scenario D: Windows Dev Machine (Git Bash / WSL2) → Central Bot Host
```powershell
# Ensure Git for Windows + OpenSSH are on PATH, and `ssh bot-server` is passwordless
coding-bot install git-hook --bot-host bot-server --label win-desktop
```

---

## 3. Worktree-Safe Resume & Client Matrix

When you run `coding-bot attach demo-repo#128`:
- **Remote origin host** (`session.host_id != local_host`): hops cleanly via `ssh -t <ssh_target> "python3 -m coding_bot session attach ... --local-only"`.
- **Main directory already moved to PR B (or has dirty uncommitted files)**: **never runs `git checkout` in place**. Instead, creates/reuses an isolated worktree under `~/.coding-bot/attach-worktrees/<repo>-pr-<num>` (automatically pruned by `coding-bot gc` once the PR closes).

| Client | Detection Signal | `session_name` Source | Resume Behavior in Isolated Worktree |
| :--- | :--- | :--- | :--- |
| `claude-cli` | `CLAUDECODE=1` / `claude` ancestry | `custom-title` → `ai-title` → first prompt | Copies `<id>.jsonl` into worktree project dir + `claude --resume <id> --fork-session` |
| `claude-ide` | `CLAUDECODE=1` + IDE env (`TERM_PROGRAM=vscode/cursor`) | Shared Claude JSONL `custom-title`/`ai-title` | Records title for IDE sidebar search (optional CLI fallback if `session_id` exists) |
| `agy-cli` | `ANTIGRAVITY_AGENT=1` / `ANTIGRAVITY_CONVERSATION_ID` / `antigravity` ancestry | `agy conversations list` TITLE → transcript prompt | `agy --resume <id>` (with `-i` worktree notice when isolated) |
| `codex-cli` | `CODEX_THREAD_ID` / `CODEX_SESSION` / `codex` ancestry | Rollout JSONL first user prompt | `codex resume <id>` |
| `cursor-ide` / `vscode-ide` / `manual` | `TERM_PROGRAM` / `CODING_BOT_CLIENT` | `CODING_BOT_SESSION_NAME` → commit subject → branch | Opens/prints isolated worktree path & `session_name` for quick IDE lookup |

> **1 Session ↔ Multiple PRs**: If you pushed PR A and PR B from the same session without `/clear`, `attach` detects the shared session across `tracked_branches`, warns you, and forks/isolates cleanly.
