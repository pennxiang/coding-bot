<h1 align="center">coding-bot</h1>

<div align="center">
  <b>Watch PRs, not terminal sessions — a zero-dependency 24/7 Git coding agent daemon with high-signal IM alerts &amp; cross-machine session resume</b><br /><br />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&logoColor=white" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/Dependencies-Zero%20(stdlib)-238636" />
  <img alt="Platforms" src="https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-58a6ff" />
  <img alt="SQLite WAL" src="https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white" />
  <img alt="Forges" src="https://img.shields.io/badge/Forges-GitHub%20%7C%20Gitea-a371f7" />
</div>

<div align="center">
  <br />
  🌏 <a href="./README.zh-CN.md">简体中文</a> · <a href="./README.md"><b>English</b></a>
</div>

<br />

<div align="center">
  <img alt="coding-bot workflow" src="./docs/assets/hero-flow.svg" width="100%" />
</div>

---

## ✨ Features

| | |
|---|---|
| **🔔 High-Signal Forge Inbox &amp; Unified IM Channels**<br/>Cuts through GitHub/Gitea noise to push only what matters to you (CI failures, review decisions + inline diff comments, `@mentions`) to **WeChat ClawBot** (with offline pending-push auto-flush), **Huawei WeLink**, **Telegram**, or **Webhook** — **zero tokens**.<br/><br/><img alt="High-Signal Inbox Alert" src="./docs/assets/feature-inbox.svg" /> | **🧭 PR-to-Session Ledger &amp; Safe Cross-Machine Attach**<br/>A universal chained Git `pre-push` hook records every push into a Local-First SQLite WAL backup and syncs to your central `coding-bot` host. Run `coding-bot attach repo#128` to resume in an **isolated worktree** (never clobbering PR B) or hop via `ssh -t` — **zero tokens**.<br/><br/><img alt="PR-to-Session Worktree Attach" src="./docs/assets/feature-session.svg" /> |
| **📋 Live Task Board &amp; Autonomous Worktree Execution**<br/>Aggregates SQLite history with live PR merge status, merge conflicts, CI checks, and review blockers (`coding-bot board` or WeChat `看板`). Dispatches `ask` / `review deep` / `debug` / `plan` / `fix` / `dev` in detached git worktrees with `.patch` failure backups &amp; automatic GC.<br/><br/><img alt="Live Task Board" src="./docs/assets/feature-board.svg" /> | **🔌 Dual-Mode Runners &amp; Three Plugin Registries**<br/>Drives official headless CLIs (`agy`, `claude`, `codex`) and zero-dependency HTTP API runners (`openai_api`, `anthropic_api`), with active-keepalive timeouts (`timeout_sec = 0` + `idle_timeout_sec`), 429 cooldown `--resume`, and clean plugin hooks.<br/><br/><img alt="Extensible Plugin Architecture" src="./docs/assets/feature-runners.svg" /> |

**Also**: 🛡️ strict single-user `allowed_users` whitelist · ⚡ ~47 MB RSS / 0% idle CPU · 🔒 zero remote PR/commit metadata leakage · 🔁 cross-repo `workspace_roots` discovery &amp; linked Draft PRs

---

## 📦 Quick Start

### 1. Install &amp; Configure (`Python 3.11+`, zero third-party deps)

```bash
git clone https://github.com/pennxiang/coding-bot.git
cd coding-bot
pip install --no-deps -e .

coding-bot init --output config.toml
coding-bot doctor --config config.toml
coding-bot run --config config.toml
```

### 2. Enable PR-to-Session Tracking (`coding-bot install git-hook`)

Covers every topology—**Local Host**, **Non-Bot Laptop**, **Remote Linux**, and **Windows**:

```bash
# Scenario A: Local Host == Bot Host (single machine or central daemon host)
coding-bot install git-hook --label bot-server

# Scenario B: Non-Bot Dev Machine (MacBook / Linux / Windows) reporting to bot-server
# (auto-infers --mode ssh, verifies bidirectional SSH before writing)
coding-bot install git-hook --bot-host bot-server --label dev-laptop

# Scenario C: Remote Linux box whose SSH alias differs from its display label
coding-bot install git-hook --bot-host bot-server --label dev-linux --ssh-target dev@10.0.0.8

# Scenario D: Interactive guided prompt (no flags to remember)
coding-bot install git-hook
```

Then inspect or resume anytime:

```bash
coding-bot sessions                       # List tracked PR/branch sessions
coding-bot attach demo-repo#128           # Isolated worktree resume or ssh -t hop
coding-bot attach demo-repo#128 --list    # Inspect multiple Agent sessions on one PR
```

<details>
<summary><b>🤖 Let your AI coding agent install &amp; set it up for you</b></summary>

Paste this prompt into Claude Code, Antigravity (`agy`), or Codex:

```text
Set up coding-bot on this machine:
1. Verify Python >= 3.11 and git are installed, then run `pip install --no-deps -e .` in this repo.
2. Run `coding-bot check-config --config config.toml` and `coding-bot doctor --config config.toml` (or guide me through `coding-bot init` if config.toml does not exist).
3. Ask me whether this machine is the central coding-bot host or a dev machine reporting to a remote --bot-host, then run `coding-bot install git-hook` accordingly.
4. Check docs/getting-started.md if any platform-specific step fails.
```

</details>

<details>
<summary><b>⚡ Command &amp; Trigger Quick Reference</b></summary>

**Git Issue / PR Comments** (`<trigger> [backend] [model] [effort] [yolo|safe] [mode] [instructions]`):
- `@coding-bot review deep` — 4-lens parallel specialist review + verifier pass
- `@coding-bot codex high fix Fix the race condition` — write-mode fix in isolated worktree
- `@coding-bot dev Implement the plan above` — opens a Draft PR following repo PR template
- `@coding-bot resume [job_id] Continue tests` — resume prior bot session
- Zero-token controls: `@coding-bot status`, `@coding-bot usage`, `@coding-bot cancel`, `@coding-bot help`

**WeChat ClawBot DM Commands**:
- `status` · `board` / `看板` · `inbox` / `消息` · `sessions` / `会话` · `usage` · `cancel` · `<repo> #<num> [mode] ...` · `new` / `重置`

See the complete command handbook in [docs/commands.md](./docs/commands.md).

</details>

<details>
<summary><b>🖥️ Platform Support Matrix (macOS / Linux / Windows)</b></summary>

| Platform | Daemon (`run`) | Git `pre-push` Hook | Background Service (`install service`) | Notes |
| :--- | :---: | :---: | :--- | :--- |
| **macOS** | ✅ Full | ✅ Full | `launchd` plist | Native Keychain + `tmux` supported |
| **Linux** | ✅ Full | ✅ Full | `systemd --user` | Ideal for 24/7 headless server |
| **Windows (WSL2)** | ✅ Full | ✅ Full | `systemd --user` | Recommended for 24/7 daemon on Windows |
| **Windows (Native)** | ✅ Supported | ✅ Git Bash | PowerShell Scheduled Task | Uses `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`; requires Git for Windows &amp; OpenSSH |

Full instructions in [docs/getting-started.md](./docs/getting-started.md).

</details>

<details>
<summary><b>❓ FAQ &amp; Troubleshooting</b></summary>

| Symptom | Cause &amp; Fix |
| :--- | :--- |
| `install git-hook` fails with SSH error | Distributed mode verifies **forward + reverse SSH** before writing anything. Configure passwordless SSH aliases in `~/.ssh/config`, ensure `pip install --no-deps -e .` was run on the central host, or pass `--allow-one-way` for push-only mode. |
| WeChat push rejected (`ret=-2`) | Tencent iLink `context_token` expired while idle. Missed high-signal alerts are automatically saved to `pending_pushes` and flushed on your next WeChat DM; configure `[notifications.welink]` or `[notifications.webhook]` for guaranteed push fallback. |
| Long `dev` / `fix` task timed out | Timeout terminates the entire process group, saves a `.patch` backup, records `session_id`, and notifies you so you can `@coding-bot resume <job_id>`. Set `timeout_sec = 0` in `[general.mode_defaults.<mode>]` to use active-keepalive (`idle_timeout_sec`) + `max_daily_tokens` instead of a hard clock limit. |
| Will `attach` overwrite my active PR B branch? | Never. If your main directory is on another branch or has uncommitted changes, `coding-bot attach` creates an isolated worktree under `~/.coding-bot/attach-worktrees/` (and forks Claude JSONL) without touching your working tree. |

</details>

---

## 📚 Documentation

- **[Getting Started &amp; Cross-Platform Setup](./docs/getting-started.md)** — macOS, Linux, Windows (WSL2 &amp; Native), and `coding-bot install service`
- **[Complete Command Reference](./docs/commands.md)** — CLI subcommands, Git comment triggers, and IM commands
- **[Configuration &amp; Safeguards](./docs/configuration.md)** — Timeout architecture (`timeout_sec`, `idle_timeout_sec`, `timeout_sec = 0`), concurrency, 429 cooldown, quotas, and channels
- **[PR-to-Session Tracking &amp; Attach](./docs/session-tracking.md)** — Local Host / Non-Bot Host / Remote Linux / Windows topologies, offline backup sync, and adapter matrix
- **[Architecture &amp; Plugin Extensibility](./docs/architecture.md)** — `register_runner_type()`, `register_channel_type()`, `register_session_adapter()`, and SQLite WAL

---

> **Security &amp; Vendor Policy**: Always restrict `allowed_users` / `allowed_user_ids` to trusted accounts. `coding-bot session` never writes machine labels, local paths, or session IDs into remote PRs or commits. Keep consumer flat-rate subscriptions single-user; prefer officially permitted headless CLIs or metered API keys for 24/7 bots.
