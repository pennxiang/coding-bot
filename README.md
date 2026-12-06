# coding-bot

Personal 24/7 Git coding agent daemon (zero external Python dependencies, Python 3.11+). Polls Gitea (including older versions via REST API v1 and subpath URLs like `/gitea`) and GitHub (PAT or `gh auth token`), filters strictly by whitelisted username + customizable trigger prefix (e.g., `@coding-bot`), and drives either official headless CLIs (`agy`, `claude`, `codex`, with optional API key/`base_url` injection) or built-in zero-dependency HTTP API agent runners (`openai_api` / `anthropic_api` — OpenAI, Anthropic, DeepSeek, Qwen, OpenRouter, LiteLLM, vLLM, plus an extensible `register_runner_type()` plugin hook) inside isolated `git worktree` sandboxes.

## Key Capabilities

- **Customizable persona & prompts**: Configure `bot_name`, `triggers`, `branch_prefix`, and optional `prompts_dir` overrides in `config.toml` (no code edits required).
- **Local repo reuse (`local_path`)**: Reuse existing local checkouts' Git object stores with isolated detached worktrees — zero duplicate bare clones, zero pollution of your working directory.
- **Dynamic cross-repo workspace (`workspace_roots`)**: Auto-discovers sibling repositories under `workspace_roots` (e.g., `~/work`), mounts them read-only via `--add-dir` for cross-repo analysis, and supports isolated cross-repo worktrees & linked Draft PRs in `fix`/`dev`.
- **Execution permission modes**: Read-only modes (`ask`, `review`, `debug`, `plan`) default to safe sandboxes (`agy --sandbox`, `claude --restricted`, `codex -s read-only`); explicit write modes (`fix`, `dev`) default to `--dangerously-skip-permissions` (controllable via `skip_permissions_on_write` or inline `yolo` / `safe` modifiers), while daemon-side `protected_branches` always guard pushes.
- **Expert-grounded prompt suite**: Built-in review & mode prompts synthesize Anthropic `claude-code-action` confidence scoring, Andrej Karpathy's surgical minimal-change guardrails, Addy Osmani's spec-and-test loops, Uncle Bob's clean boundaries, and Peter Steinberger's (`@steipete`) high-signal agentic workflow.
- **Issue/PR-close lifecycle GC**: Records bot-created CLI `session_id` / `conversation_id` in SQLite and automatically cleans up only bot-owned sessions (`agy conversations clean` / `compact`, Claude session JSONL), task logs, temp PR refs, and orphan worktrees once an Issue/PR is closed or past TTL.
- **Per-issue concurrency & long-running resilience**: Different PRs/Issues in the same repository run concurrently via isolated worktrees up to dual global limits (`max_concurrent_jobs` / `max_concurrent_write_jobs`), while same-issue tasks stay serialized. Uses real-time `stream-json` logging, structured `result.status` validation, error classification with per-backend 429 global cooldown + single-probe recovery + automatic `--resume` retries, separate `idle_timeout_sec` stall detection, automatic `.patch` backup on write failure, and `@trigger resume [job_id]` session continuation.
- **Post-push hooks & Phase-2 automation**: Supports declarative `post_push_cmd` / `post_push_comment` per repository plus dynamic agentic `post_push_task` turns executed on the clean, already-pushed `HEAD` before worktree cleanup (ideal for commit-bound review evidence upload, PR body refresh, or `/ci build` triggers).
- **Out-of-band progress & quota guard**: Keeps Gitea/GitHub threads clean (placeholder + final result only) while streaming live status cards via Telegram Bot (`editMessageText` in place) or Webhook, tracking daily token usage, enforcing optional daily circuit breakers, and querying/alerting on `agy usage --json`.
- **Personal WeChat ClawBot (`[weixin]`, zero dependencies)**: Native Python stdlib client for Tencent's iLink Bot protocol (`coding-bot weixin-login` QR scan) supporting bidirectional WeChat DM commands (`status`, `board` / `看板`, `inbox` / `消息`, `usage`, `cancel`, `<repo> #<num> ...`), pure natural-language read-only assistant mode with multi-turn session TTL (`new` to reset), and best-effort completion alerts.
- **High-Signal Forge Inbox Watcher (`[inbox]`, zero tokens)**: Filters out noisy Gitea/GitHub notifications and pushes only high-signal events relevant to you (your PRs/Issues, assigned, requested reviews, bot-touched items, and `@mentions`) — aggregating PR review summaries + inline diff comments into one card, capturing GitHub standalone PR inline replies & optional cross-repo GitHub `/notifications`, pushing CI failures immediately (Commit Status, GitHub Check Runs, and Jenkins/GitHub Actions bot comments), debouncing all-pass CI summaries, and supporting history recall via WeChat `消息`/`inbox` or `coding-bot inbox`.
- **Built-in Task Board (zero dependencies)**: Aggregates SQLite task history with live Gitea/GitHub Issue/PR status (`open`/`merged`/`closed`), merge conflicts, CI check runs / commit statuses, and review states (`APPROVED` / `REQUEST_CHANGES`) to pinpoint exactly where every item is blocked. Viewable via CLI (`coding-bot board [--json]`) or WeChat (`board` / `看板`).
- **PR-to-Session Ledger & Worktree-Safe Cross-Machine Attach (`coding-bot session`, zero tokens)**: Universal chained Git `pre-push` hook (`coding-bot session install-hook`) records `(host_id, client_id, session_id, session_name, cwd)` into a Local-First SQLite WAL backup and idempotently syncs to the central `coding-bot` ledger (with automatic PR number backfilling and CI failure alert enrichment). Pluggable `SessionAdapter`s (`claude-cli`, `claude-ide`, `agy-cli`, `codex-cli`, generic IDE fallback + `register_session_adapter()`) let `coding-bot attach <repo>#<pr>` resume locally inside an isolated `git worktree` (never clobbering another active branch) or hop cleanly via `ssh -t` to the origin machine.
- **Dual-Mode Agent Backends & Extensible Plugin Registries**: Run official CLIs (`agy`, `claude`, `codex`, with optional `api_key_env`/`base_url`/`env` injection) or built-in zero-dependency HTTP API runners (`type = "openai_api"` / `type = "anthropic_api"`) with sandboxed read/write tools, local session resume, and token accounting. Messaging integrations are unified under `coding_bot/channels/` (`MessageChannel` + `register_channel_type()` / `unregister_channel_type()`), and custom harnesses plug in cleanly via `register_runner_type()`.

## Trigger Syntax

```text
<trigger> [backend] [model] [effort] [yolo|safe] [mode] [自然语言补充...]
```

Examples (with `triggers = ["@coding-bot"]`, customizable to any prefix in `config.toml`):
- `@coding-bot agy neon high review`
- `@coding-bot review deep` (4-lens parallel specialist review + independent Verifier reflection pass)
- `@coding-bot review security perf`
- `@coding-bot codex high fix 修一下这里的并发竞争`
- `@coding-bot claude opus max plan 给这个需求出个实现方案`
- `@coding-bot debug 为什么重连时会 panic？`
- `@coding-bot dev 按楼上方案实现` (or alias `do`; creates Draft PR following repo PR template)
- `@coding-bot resume job-xxxxxxxxxx 继续完成测试` (or alias `continue`; resumes prior CLI session)
- `@coding-bot 这个 PR 改了什么？` (defaults to read-only `ask` mode)
- Control commands (0 tokens): `@coding-bot status`, `@coding-bot usage`, `@coding-bot cancel`, `@coding-bot help`

## Quick Start

1. Verify at least one headless CLI is installed and logged in:
   ```bash
   agy --version && agy models
   claude --version
   codex --version
   ```
2. Generate your customized `config.toml`:
   ```bash
   python3 -m coding_bot init --output config.toml
   ```
   Or copy `config.example.toml` to `config.toml` and edit `bot_name`, `triggers`, `workspace_roots`, and `[[repos]]`.
3. Validate configuration, credentials, and local repos:
   ```bash
   python3 -m coding_bot check-config --config config.toml
   python3 -m coding_bot doctor --config config.toml
   ```
4. Test a single poll, view the task board or inbox, or run a manual GC pass:
   ```bash
   python3 -m coding_bot -v poll-once --config config.toml
   python3 -m coding_bot board --config config.toml
   python3 -m coding_bot inbox --config config.toml --poll
   python3 -m coding_bot gc --config config.toml
   ```
5. Run 24/7 via macOS `launchd` LaunchAgent or detached `tmux`:
   ```bash
   # Option A: macOS launchd (boot auto-start)
   mkdir -p ~/.coding-bot/logs
   python3 -m coding_bot render-plist --config config.toml \
     --output ~/Library/LaunchAgents/com.user.coding-bot.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.coding-bot.plist

   # Option B: detached tmux auto-restart loop (works cleanly over headless SSH)
   tmux new-session -d -s coding-bot zsh deploy/run-forever.sh
   ```
6. Optional: override any built-in prompt without modifying source code by setting `prompts_dir = "~/.coding-bot/prompts"` and placing matching relative files (e.g. `~/.coding-bot/prompts/review/quality.md`).

> **Vendor policy note**: Keep consumer flat-rate subscriptions strictly personal and single-user (`allowed_users` / `allowed_user_ids`). For 24/7 headless daemons or messaging bots, prefer officially permitted headless CLIs (such as unmodified `agy -p`) or metered API keys rather than routing consumer Claude Pro/Max OAuth subscriptions through automated third-party harnesses.
