# Command Reference (`coding-bot`)

**English** | [简体中文](./zh-CN/commands.md)

Complete reference for CLI subcommands, Git comment triggers, and bidirectional IM commands.

---

## 1. Setup & Installation Commands

| Command | Purpose | Examples |
| :--- | :--- | :--- |
| `coding-bot init` | Generate `config.toml` interactively (or `--defaults`) | `coding-bot init --output config.toml` |
| `coding-bot check-config` | Validate `config.toml` syntax & constraints | `coding-bot check-config --config config.toml` |
| `coding-bot doctor` | Check `git`, CLI binaries (`~` supported), API keys, forge tokens, local repos, WeChat/WeLink, and `hook.toml` | `coding-bot doctor --config config.toml` |
| `coding-bot install git-hook` | Install global chained `pre-push` hook + `~/.coding-bot/hook.toml` (auto-infers `local` vs `ssh`, runs bidirectional SSH check before writing) | See scenarios below |
| `coding-bot install service` | Generate background service manifest (`macos` launchd / `linux` systemd / `windows` Scheduled Task) | `coding-bot install service --platform auto --config config.toml` |
| `coding-bot weixin-login` | Scan QR code to bind personal WeChat ClawBot | `coding-bot weixin-login --config config.toml` |
| `coding-bot test-notify` | Send a synthetic connectivity test notification to configured channels | `coding-bot test-notify --config config.toml` |

> **Backward-compatible aliases**: `coding-bot session install-hook` (alias of `install git-hook`) and `coding-bot render-plist` (alias of `install service --platform macos`) remain supported.

### `coding-bot install git-hook` — All Scenarios

```bash
# Scenario A: Local Host == Bot Host (single machine or central daemon machine)
coding-bot install git-hook --label bot-server

# Scenario B: Non-Bot Dev Laptop (macOS / Linux / Windows) reporting to central bot host
# (--mode ssh and --ssh-target dev-laptop are inferred automatically!)
coding-bot install git-hook --bot-host bot-server --label dev-laptop

# Scenario C: Remote Linux Dev Box whose SSH alias differs from display label
coding-bot install git-hook --bot-host bot-server --label dev-linux --ssh-target dev@10.0.0.8

# Scenario D: Push-only edge machine (reverse SSH not configured yet)
coding-bot install git-hook --bot-host bot-server --label edge-box --allow-one-way

# Scenario E: Interactive guided prompt (no flags to memorize)
coding-bot install git-hook
```

---

## 2. Runtime & Operations Commands

| Command | Purpose | Common Flags |
| :--- | :--- | :--- |
| `coding-bot run` | Start the 24/7 polling loop, inbox watcher, channels, and GC | `--config config.toml`, `-v` |
| `coding-bot poll-once` | Run one poll pass, drain queued jobs, and exit | `--config config.toml` |
| `coding-bot board` | Show live Task Board (PR state, merge conflicts, CI & review blockers) | `--days 14`, `--limit 30`, `--json`, `--no-remote` |
| `coding-bot inbox` | Show recent high-signal forge alerts or trigger an immediate poll | `--poll`, `--limit 15`, `--json` |
| `coding-bot digest` | Print (or push via `--send`) the zero-token daily PR summary with cleanup & resume hints | `--state all\|open\|merged`, `--repo my-repo`, `--host dev-laptop`, `--send` |
| `coding-bot usage` | Show daily token totals and `agy` subscription quota | `--config config.toml` |
| `coding-bot gc` | Run one manual lifecycle GC pass (closed PR sessions, logs, attach worktrees) | `--config config.toml` |
| `coding-bot parse` | Dry-run parse a Git comment locally | `--repo org/repo --author alice "@coding-bot review"` |

---

## 3. PR-to-Session Ledger & Resume Commands

| Command | Purpose | Examples |
| :--- | :--- | :--- |
| `coding-bot sessions` | Shortcut for `coding-bot session list` — list tracked PR/branch sessions (each PR shows its latest session) | `coding-bot sessions --prs --mine` (only PRs pushed from this machine)<br>`coding-bot sessions --prs --open --mine`<br>`coding-bot sessions --host dev-laptop --limit 20` |
| `coding-bot watch` | Live zero-token LAN/local terminal & `tmux` stream of PR merge/close/push events + real-time inbox alerts (auto-reconnects with zero missed events; `--notify` enables native macOS/Linux desktop popups) | `coding-bot watch --notify`<br>`coding-bot watch --mine --interval 15`<br>`coding-bot watch --repo my-repo --recent-events 5`<br>`coding-bot watch --once` |
| `coding-bot session sync` | Replay unsynced records from `~/.coding-bot/local-sessions.db` to central host | `coding-bot session sync` |
| `coding-bot session prune` | Remove junk records from local-filesystem unit-test pushes or non-branch refs | `coding-bot session prune` |
| `coding-bot attach <target>` | Resume the session that produced a PR or branch (isolated worktree if main dir moved/dirty, or `ssh -t` hop if remote) | `coding-bot attach demo-repo#128`<br>`coding-bot attach demo-repo#128 --list`<br>`coding-bot attach demo-repo#128 --dry-run`<br>`coding-bot attach demo-repo#128 --worktree`<br>`coding-bot attach demo-repo#128 --session-id 845bc7` |
| `coding-bot session ping` | Verify local or central ledger reachability | `coding-bot session ping --db ~/.coding-bot/state.db` |

---

## 4. Git Issue / PR Comment Triggers

Syntax:
```text
<trigger> [backend] [model] [effort] [yolo|safe] [mode] [additional instructions...]
```

| Mode | Permission Level | Behavior |
| :--- | :--- | :--- |
| `ask` *(default)* | Read-only sandbox | Answer questions about the codebase/PR without modifying files |
| `review` | Read-only sandbox | Structured code review (`review deep` runs 4 parallel specialist lenses + verifier) |
| `debug` | Read-only sandbox | Root-cause analysis for bugs, panics, or CI failures |
| `plan` | Read-only sandbox | Produce an implementation plan without editing code |
| `fix` | Write (isolated worktree) | Fix bugs / review comments and push to PR branch (respects `protected_branches`) |
| `dev` *(alias `do`)* | Write (isolated worktree) | Implement feature and open a Draft PR following repo PR template |
| `resume` *(alias `continue`)* | Inherits prior mode | Resume previous bot job session (`@coding-bot resume [job_id] ...`) |
| `status` / `usage` / `cancel` / `help` | Zero tokens | Instant daemon control replies |

---

## 5. Bidirectional IM Commands (WeChat ClawBot)

| DM Message | Action |
| :--- | :--- |
| `status` | Running & recent tasks + today's token usage |
| `board` / `看板` `[days]` | Live Task Board summary |
| `inbox` / `消息` `[limit]` | Recent high-signal alerts |
| `sessions` / `会话` `[pr] [open] [host] [limit]` | Zero-token tracked PR/branch ledger (e.g. `会话 pr open`, `会话 dev-laptop`) |
| `digest` / `汇总` / `日报` `[open\|merged] [repo] [host]` | Zero-token daily PR summary (e.g. `日报 open`, `日报 merged my-repo`) |
| `usage` | Daily token usage & subscription quota |
| `cancel [repo] #<num>` | Cancel an active job |
| `<repo> #<num> [mode] [prompt]` | Dispatch a Git forge task from mobile |
| `new` / `重置` | Reset read-only natural-language chat context |
| *(Any natural language)* | Read-only local repo Q&A (when `chat_enabled = true`) |
