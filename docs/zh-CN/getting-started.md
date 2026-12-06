# 快速开始与跨平台部署

[English](../getting-started.md) | **简体中文**

`coding-bot` 仅依赖 **Python 3.11+** 与 **Git**，**零任何第三方 Python 依赖包**。

---

## 1. 安装 `coding-bot` 命令行

克隆仓库并建议注册全局 `coding-bot` 入口（方便在任意目录执行短命令，也确保异机 SSH 过来时能直接找到 `coding_bot` 模块）：

```bash
git clone https://github.com/pennxiang/coding-bot.git
cd coding-bot

# 方式 A：可编辑模式安装 CLI 入口（不从 PyPI 下载任何依赖）
pip install --no-deps -e .

# 方式 B：不安装，直接以模块方式运行
python3 -m coding_bot --help
```

> **分布式 SSH 提醒**：在运行中心 `coding-bot` 守护进程的机器上执行过 `pip install --no-deps -e .` 后，其他开发机通过 `ssh <bot-host> "python3 -m coding_bot session ping"` 上报时即可直接在 `$HOME` 下找到该包，无需额外配置 `PYTHONPATH`。

---

## 2. 生成并校验配置

```bash
coding-bot init --output config.toml
coding-bot check-config --config config.toml
coding-bot doctor --config config.toml
```

本地自测单次轮询与通知通道：

```bash
coding-bot -v poll-once --config config.toml
coding-bot board --config config.toml
coding-bot inbox --config config.toml --poll
coding-bot test-notify --config config.toml
```

---

## 3. 各平台常驻部署指南（macOS / Linux / Windows）

### macOS
- **完整支持**：24/7 守护进程、全部 CLI/API 执行器、`launchd` 开机自启、macOS Keychain 密钥托管、全局链式 Git `pre-push` hook。
- **方式 A：`launchd` LaunchAgent（开机自启）**
  ```bash
  mkdir -p ~/.coding-bot/logs
  coding-bot install service --platform macos --config config.toml \
    --output ~/Library/LaunchAgents/com.user.coding-bot.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.coding-bot.plist
  ```
- **方式 B：`tmux` 后台自拉起循环**
  ```bash
  tmux new-session -d -s coding-bot zsh deploy/run-forever.sh
  ```

### Linux
- **完整支持**：24/7 守护进程、全部 CLI/API 执行器、`systemd --user` 常驻与全局链式 `pre-push` hook。
- **`systemd --user` 常驻服务**：
  ```bash
  coding-bot install service --platform linux --config config.toml \
    --output ~/.config/systemd/user/coding-bot.service
  systemctl --user daemon-reload
  systemctl --user enable --now coding-bot
  journalctl --user -u coding-bot -f
  ```

### Windows（WSL2 与原生 Windows）
- **方式 A：WSL2（Ubuntu，24/7 守护进程首选）**
  - 在 WSL2 内完全按照上述 **Linux** 步骤部署即可，全部功能与原生 Linux 一致。
- **方式 B：原生 Windows（PowerShell + Git for Windows）**
  - 底层已通过独立平台适配层隔离，**不影响 macOS/Linux**：Windows 下自动使用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F /PID` 回收进程树、PowerShell CIM 探测父进程链，并在 Git Bash 中自动切换 `;` 作为 `PYTHONPATH` 分隔符。
  - 环境要求：Python 3.11+、[Git for Windows](https://git-scm.com/download/win)（自带 Git Bash 执行 hook）与 OpenSSH 客户端（`ssh`）。
  - **在 Windows 开发机上安装 Hook 并上报到远程 macOS/Linux 中心机**：
    ```powershell
    coding-bot install git-hook --bot-host bot-server --label win-desktop
    ```
  - **如需在原生 Windows 常驻运行守护进程**：
    ```powershell
    coding-bot install service --platform windows --config config.toml --output install-task.ps1
    powershell -ExecutionPolicy Bypass -File .\install-task.ps1
    ```
