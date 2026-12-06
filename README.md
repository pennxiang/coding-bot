# coding-bot

English | [简体中文](README.zh-CN.md)

A personal 24/7 Git coding agent daemon built with **zero external Python dependencies** (Python 3.11+).

`coding-bot` bridges **Git forges** (Gitea & GitHub), **AI coding agents** (headless CLIs & direct HTTP API runners), **messaging channels** (WeChat, WeLink, Telegram, Webhook), and a **PR-to-Session ledger** so you can shift your attention from babysitting terminal sessions to watching PRs.

---

## Architecture Overview

```text
  GitHub / Gitea (PRs, Issues, Reviews, CI)        Dev Machines (pre-push hook)
                 │                                              │
                 ▼                                              ▼
      ┌──────────────────────────────────────────────────────────────┐
      │                    coding-bot daemon (SQLite WAL)            │
      │  • Comment Trigger Engine   • High-Signal Forge Inbox        │
      │  • Isolated Git Worktrees   • PR-to-Session Ledger & Sync    │
      │  • Per-Issue Concurrency    • Lifecycle GC & Quota Guard     │
      └──────────────┬───────────────────────────────┬───────────────┘
                     │                               │
                     ▼                               ▼
     Pluggable Agent Runners                 Pluggable Channels
     • Headless CLIs: agy / claude / codex   • WeChat ClawBot (bidirectional + offline queue)
     • HTTP API: openai_api / anthropic_api  • WeLink Group Robot / Telegram / Webhook
     • Custom: register_runner_type()        • Custom: register_channel_type()
```

---

## Key Capabilities

### 1. Git Forge Automation (Gitea & GitHub)
- **Strict security whitelist**: Only comments from `allowed_users` matching configurable `triggers` (e.g. `@coding-bot`) can dispatch tasks.
- **Full GitHub & Gitea support**: Works with GitHub (`gh auth token` / PAT / GitHub Enterprise) and Gitea (including older versions via REST API v1, subpath URLs like `/gitea`, and `tea` CLI login).
- **Local repo reuse & cross-repo workspace**: Reuses existing local clones (`local_path`) with isolated detached `git worktree` sandboxes—zero duplicate bare clones and zero working-tree pollution. Auto-discovers sibling repositories under `workspace_roots` for cross-repo analysis and linked Draft PRs.
- **Safe permission tiers**: Read-only modes (`ask`, `review`, `debug`, `plan`) default to sandboxed execution; explicit write modes (`fix`, `dev`) guard `protected_branches`, back up uncommitted `.patch` diffs on failure, and support declarative `post_push_cmd` / `post_push_comment` hooks.
- **Per-issue concurrency & resilience**: Parallel execution across different PRs/Issues with per-issue serialization, real-time streaming logs, 429 rate-limit global cooldown with automatic `--resume`, idle stall detection, and Issue/PR-close lifecycle GC.

### 2. Dual-Mode Agent Backends & Extensibility
- **Official headless CLIs**: `agy`, `claude`, and `codex` (with optional `api_key_env` / `api_key_keychain` / `base_url` / custom `env` injection).
- **Zero-dependency HTTP API runners**: Built-in `type = "openai_api"` (OpenAI, DeepSeek, Qwen, OpenRouter, LiteLLM, vLLM, etc.) and `type = "anthropic_api"` with sandboxed read/write tools, local session resume, and token accounting.
- **Expert-grounded prompt suite**: Built-in mode & multi-lens `review deep` prompts (overridable via `prompts_dir` without modifying source code).

### 3. Unified Messaging Channels & High-Signal Forge Inbox (Zero Tokens)
- **High-Signal Forge Inbox Watcher (`[inbox]`)**: Cuts through noisy GitHub/Gitea notifications and pushes only events relevant to you (your PRs/Issues, assigned items, review requests, bot-touched items, and `@mentions`):
  - Aggregates PR review decisions + inline diff comments into one card.
  - Pushes CI failures immediately (Commit Status, GitHub Check Runs, CI bot comments) and debounces all-pass CI summaries.
  - Supports optional cross-repo GitHub `/notifications` polling.
- **Unified bidirectional channel layer (`coding_bot/channels/`)**:
  - **WeChat ClawBot (`[weixin]`)**: Pure stdlib Tencent iLink Bot client with QR login (`coding-bot weixin-login`), bidirectional DM commands (`status`, `board`, `inbox`, `sessions`, `usage`, `cancel`, `<repo> #<num> ...`), read-only natural-language chat, and a persistent **offline pending-push queue** that auto-flushes missed alerts whenever your next DM refreshes `context_token`.
  - **Huawei WeLink (`[notifications.welink]`)**: Native Group Robot webhook push with auto-chunking and token-redacted diagnostics.
  - **Telegram (`[notifications.telegram]`)**: Live in-place status cards (`editMessageText`) and alerts.
  - **Generic Webhook (`[notifications.webhook]`)**: Structured JSON events for WeCom, Feishu, Slack, Bark, or custom relays.
- **Built-in Task Board (`coding-bot board`)**: Aggregates SQLite task history with live PR state (`open`/`merged`/`closed`), merge conflicts, CI status, and review decisions to pinpoint blockers.

### 4. PR-to-Session Ledger & Worktree-Safe Cross-Machine Attach (Zero Tokens)
Stop keeping dozens of terminal tabs open after opening a PR. Push, forget, and jump back only when CI fails or a reviewer comments:
- **Universal chained Git `pre-push` hook (`coding-bot session install-hook`)**: Automatically records `(repo_slug, branch, host_id, ssh_target, client_id, session_id, session_name, cwd)` into a Local-First SQLite WAL backup (`~/.coding-bot/local-sessions.db`) and idempotently syncs to the central `coding-bot` machine (`state.db`), while preserving any repo-local `.git/hooks/pre-push` hook.
- **Automatic PR binding & alert enrichment**: When `InboxWatcher` polls open PRs, it backfills `pr_number` / `pr_title` / `pr_url` onto tracked branches and attaches origin session metadata + a `coding-bot attach <repo>#<pr>` hint directly onto CI failure and review alerts.
- **Pluggable `SessionAdapter`s**: Built-in support for `claude-cli`, `claude-ide`, `agy-cli`, `agy-ide`, `codex-cli`, and generic IDE/manual fallback (`cursor-ide`, `vscode-ide`, `manual`) with readable `session_name` extraction.
- **Worktree-safe local & SSH cross-machine resume**: If your main repo directory has already moved on to another branch or has uncommitted work, `coding-bot attach` automatically creates an isolated worktree under `~/.coding-bot/attach-worktrees/` (and projects Claude JSONL + `--fork-session`), or hops via `ssh -t` when the PR was pushed from another machine.

---

## Quick Start

### 1. Prerequisites
- Python 3.11+ (zero `pip install` needed)
- `git`
- At least one agent backend: an installed CLI (`agy`, `claude`, `codex`) **or** an HTTP API key (`openai_api` / `anthropic_api`)

### 2. Generate & Validate Configuration
```bash
# Interactive setup (or copy config.example.toml to config.toml)
python3 -m coding_bot init --output config.toml

# Validate syntax, credentials, binaries, and local repositories
python3 -m coding_bot check-config --config config.toml
python3 -m coding_bot doctor --config config.toml
```

### 3. Test Locally
```bash
python3 -m coding_bot -v poll-once --config config.toml
python3 -m coding_bot board --config config.toml
python3 -m coding_bot inbox --config config.toml --poll
python3 -m coding_bot test-notify --config config.toml
```

### 4. Run 24/7
```bash
# Option A: macOS launchd (boot auto-start)
mkdir -p ~/.coding-bot/logs
python3 -m coding_bot render-plist --config config.toml \
  --output ~/Library/LaunchAgents/com.user.coding-bot.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.coding-bot.plist

# Option B: Detached tmux auto-restart loop (great for headless SSH servers)
tmux new-session -d -s coding-bot zsh deploy/run-forever.sh
```

---

## Trigger Syntax & Commands

### Git Issue / PR Comment Triggers
```text
<trigger> [backend] [model] [effort] [yolo|safe] [mode] [additional instructions...]
```

Examples (with `triggers = ["@coding-bot"]`):
- `@coding-bot agy neon high review`
- `@coding-bot review deep` (4-lens parallel specialist review + independent verifier pass)
- `@coding-bot review security perf`
- `@coding-bot codex high fix Fix the race condition in session sync`
- `@coding-bot claude opus max plan Propose an implementation plan`
- `@coding-bot debug Why does reconnect panic under load?`
- `@coding-bot dev Implement the plan above` (creates a Draft PR following repo PR template)
- `@coding-bot resume [job_id] Continue fixing the remaining tests`
- `@coding-bot What changed in this PR?` (defaults to read-only `ask` mode)
- Zero-token control commands: `@coding-bot status`, `@coding-bot usage`, `@coding-bot cancel`, `@coding-bot help`

### PR-to-Session Hook & Cross-Machine Attach
```bash
# 1. On the machine running coding-bot (single-machine or central hub):
python3 -m coding_bot session install-hook --label bot-server --ssh-target bot-server --mode local

# 2. On another dev machine (verifies bidirectional SSH before installing):
python3 -m coding_bot session install-hook --label dev-laptop --ssh-target dev-laptop --mode ssh --bot-host bot-server

# 3. Inspect ledger / sync offline backup / resume a PR's origin session:
python3 -m coding_bot session list
python3 -m coding_bot session sync
python3 -m coding_bot attach my-repo#123             # local isolated worktree or ssh -t hop
python3 -m coding_bot attach my-repo#123 --list      # list all historical sessions on this PR
python3 -m coding_bot attach my-repo#123 --dry-run   # preview resolved directory & command
```

### Bidirectional IM Commands (WeChat ClawBot)
Send a DM to your bound ClawBot:
- `status` — Active & recent jobs + daily token usage
- `board` / `看板` `[days]` — Live PR state, CI & review blockers
- `inbox` / `消息` `[limit]` — Recent high-signal alerts
- `sessions` / `会话` `[limit]` — Tracked PR/branch session ledger
- `usage` — Daily token usage & subscription quota
- `cancel [repo] #<num>` — Cancel an active job
- `<repo> #<num> [mode] [instructions]` — Dispatch a Git forge task from your phone
- `new` / `重置` — Reset read-only natural-language chat context

---

## Extensibility & Plugin Hooks

`coding-bot` keeps its core decoupled via three lightweight registries:
- **Agent runners** (`coding_bot/runners/`): `register_runner_type("my_harness", factory)`
- **Messaging channels** (`coding_bot/channels/`): `register_channel_type("my_im", factory)` / `unregister_channel_type(name)`
- **Session adapters** (`coding_bot/sessions/adapters/`): `register_session_adapter(MyAdapter())`
- **Custom prompts**: Set `prompts_dir = "~/.coding-bot/prompts"` in `config.toml` and place matching relative files (e.g. `review/quality.md`) to override built-in prompts without touching source code.

---

## Security & Vendor Policy Note

- **Strict single-user access control**: Always restrict `allowed_users` and `allowed_user_ids` to trusted accounts.
- **No remote metadata leakage**: `coding-bot session` never writes hostnames, local paths, or session IDs into commit messages or remote PR bodies—everything stays inside your private SQLite ledger.
- **Vendor policy**: Keep consumer flat-rate subscriptions strictly personal and single-user. For 24/7 headless daemons or messaging bots, prefer officially permitted headless CLIs or metered API keys rather than routing consumer OAuth subscriptions through automated third-party harnesses.
