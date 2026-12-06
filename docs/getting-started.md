# Getting Started & Cross-Platform Setup

**English** | [简体中文](./zh-CN/getting-started.md)

`coding-bot` requires **Python 3.11+** and **Git** with **zero third-party Python dependencies**.

---

## 1. Install `coding-bot` CLI

Clone the repository and optionally expose the `coding-bot` command on your `PATH` (recommended so remote SSH hops and short commands work from any directory):

```bash
git clone https://github.com/pennxiang/coding-bot.git
cd coding-bot

# Option A: Install editable CLI entry point (zero dependencies pulled from PyPI)
pip install --no-deps -e .

# Option B: Run directly without installing
python3 -m coding_bot --help
```

> **Distributed SSH note**: On the central machine running `coding-bot`, installing with `pip install --no-deps -e .` ensures remote machines invoking `ssh <bot-host> "python3 -m coding_bot session ping"` find the package immediately from `$HOME`.

---

## 2. Generate & Validate Configuration

```bash
coding-bot init --output config.toml
coding-bot check-config --config config.toml
coding-bot doctor --config config.toml
```

Test a single poll cycle and outbound notification:

```bash
coding-bot -v poll-once --config config.toml
coding-bot board --config config.toml
coding-bot inbox --config config.toml --poll
coding-bot test-notify --config config.toml
```

---

## 3. Platform-Specific Setup & 24/7 Service

### macOS
- **Supported**: Full daemon, all CLI/API runners, `launchd`, macOS Keychain secret resolution, and chained Git `pre-push` hook.
- **24/7 LaunchAgent**:
  ```bash
  mkdir -p ~/.coding-bot/logs
  coding-bot install service --platform macos --config config.toml \
    --output ~/Library/LaunchAgents/com.user.coding-bot.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.coding-bot.plist
  ```
- **Alternative (`tmux`)**:
  ```bash
  tmux new-session -d -s coding-bot zsh deploy/run-forever.sh
  ```

### Linux
- **Supported**: Full daemon, all CLI/API runners, `systemd --user`, and chained Git `pre-push` hook.
- **24/7 `systemd --user` service**:
  ```bash
  coding-bot install service --platform linux --config config.toml \
    --output ~/.config/systemd/user/coding-bot.service
  systemctl --user daemon-reload
  systemctl --user enable --now coding-bot
  journalctl --user -u coding-bot -f
  ```

### Windows (WSL2 & Native Windows)
- **Option A — WSL2 (Ubuntu, Recommended for 24/7 daemon)**:
  - Follow the **Linux** instructions inside WSL2. Every feature works identically to native Linux.
- **Option B — Native Windows (PowerShell + Git for Windows)**:
  - `coding-bot` isolates Windows process trees via `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F /PID`, uses PowerShell CIM for parent process detection, and emits a Git Bash compatible `pre-push` hook (`;` `PYTHONPATH` separator auto-detected).
  - Prerequisites: Python 3.11+, [Git for Windows](https://git-scm.com/download/win) (provides Git Bash `sh` for Git hooks), and OpenSSH client (`ssh`).
  - Install Git hook on a Windows dev machine reporting to a central macOS/Linux bot host:
    ```powershell
    coding-bot install git-hook --bot-host bot-server --label win-desktop
    ```
  - Generate a Windows Scheduled Task registration script (if running the daemon natively on Windows):
    ```powershell
    coding-bot install service --platform windows --config config.toml --output install-task.ps1
    powershell -ExecutionPolicy Bypass -File .\install-task.ps1
    ```
