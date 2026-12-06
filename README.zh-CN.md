<h1 align="center">coding-bot</h1>

<div align="center">
  <b>只盯 PR，不再盯终端会话 —— 零第三方依赖的 24/7 Git 编程 Agent 守护进程、高信号 IM 告警与跨机原会话恢复</b><br /><br />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&logoColor=white" />
  <img alt="零依赖" src="https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E9%9B%B6%E7%AC%AC%E4%B8%89%E6%96%B9%E5%BA%93-238636" />
  <img alt="跨平台" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-macOS%20%7C%20Linux%20%7C%20Windows-58a6ff" />
  <img alt="SQLite WAL" src="https://img.shields.io/badge/%E5%AD%98%E5%82%A8-SQLite%20WAL-003B57?logo=sqlite&logoColor=white" />
  <img alt="Git 平台" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-GitHub%20%7C%20Gitea-a371f7" />
</div>

<div align="center">
  <br />
  🌏 <a href="./README.zh-CN.md"><b>简体中文</b></a> · <a href="./README.md">English</a>
</div>

<br />

<div align="center">
  <img alt="coding-bot 核心闭环示意图" src="./docs/assets/zh-CN/hero-flow.svg" width="100%" />
</div>

---

## ✨ 核心特性

| | |
|---|---|
| **🔔 高信号 Forge Inbox 与统一 IM 通道**<br/>过滤 GitHub/Gitea 海量噪音，仅将与你强相关的关键事件（CI 失败、PR Review 结论 + 行内 diff 评论、`@提及`）实时推送到 **微信 ClawBot**（带离线补发队列）、**华为 WeLink**、**Telegram** 或 **Webhook** —— **零 Token 消耗**。<br/><br/><img alt="高信号告警卡片示意图" src="./docs/assets/zh-CN/feature-inbox.svg" /> | **🧭 PR ↔ 会话台账与 Worktree 安全跨机恢复**<br/>通过全局链式 Git `pre-push` hook 自动记录推送机器、客户端与 `session_name`，先落本机 SQLite 离线备份再幂等同步中心机。CI 报错时执行 `coding-bot attach repo#128`，自动在**独立 worktree** 恢复或 `ssh -t` 跳回原机 —— **零 Token 消耗**。<br/><br/><img alt="PR-会话隔离恢复示意图" src="./docs/assets/zh-CN/feature-session.svg" /> |
| **📋 实时任务看板与隔离工作树执行**<br/>聚合 SQLite 历史与远端 PR 合入状态、合并冲突、CI 与 Review 卡点（`coding-bot board` 或微信发 `看板`）。在隔离 `git worktree` 中执行 `ask` / `review deep` / `debug` / `plan` / `fix` / `dev`，失败自动备份 `.patch` 且 PR 关闭自动 GC。<br/><br/><img alt="任务看板示意图" src="./docs/assets/zh-CN/feature-board.svg" /> | **🔌 双模式执行器与三套插件注册表**<br/>同时支持官方无头 CLI（`agy`、`claude`、`codex`）与零依赖 HTTP API Runner（`openai_api`、`anthropic_api`），支持活跃续命模式（`timeout_sec = 0` + `idle_timeout_sec`）、429 冷却自动 `--resume` 及高度解耦的插件注册机制。<br/><br/><img alt="插件扩展架构示意图" src="./docs/assets/zh-CN/feature-runners.svg" /> |

**同时具备**：🛡️ 严格 `allowed_users` 白名单 · ⚡ 实测 ~47 MB 常驻内存 / 0% 空闲 CPU · 🔒 绝不向远端 PR/Commit 泄漏本机或会话元数据 · 🔁 `workspace_roots` 跨仓分析与联动 Draft PR

---

## 📦 快速开始

### 1. 安装与初始化（`Python 3.11+`，零第三方依赖）

```bash
git clone https://github.com/pennxiang/coding-bot.git
cd coding-bot
pip install --no-deps -e .

coding-bot init --output config.toml
coding-bot doctor --config config.toml
coding-bot run --config config.toml
```

### 2. 开启 PR-会话台账 Hook（`coding-bot install git-hook`）

完整覆盖 **本机即中心机（Local Host）**、**非 Bot 开发机**、**远程 Linux** 与 **Windows** 场景：

```bash
# 场景 A：本机就是 coding-bot 机器（单机模式 / 中心守护机，例如 bot-server）
coding-bot install git-hook --label bot-server

# 场景 B：非 Bot 开发机（MacBook / Linux / Windows）上报到中心机
# （自动推断 --mode ssh，安装前强制跑正向 + 反向 SSH 连通性测试）
coding-bot install git-hook --bot-host bot-server --label dev-laptop

# 场景 C：远程 Linux 开发机（SSH 别名与展示标签不同）
coding-bot install git-hook --bot-host bot-server --label dev-linux --ssh-target dev@10.0.0.8

# 场景 D：记不住参数？无参直接进入交互式引导
coding-bot install git-hook
```

随时速查或一键回原会话现场：

```bash
coding-bot sessions                       # 查看所有已登记的 PR/分支会话
coding-bot attach demo-repo#128           # 本机隔离 worktree 恢复或 ssh -t 跳原机
coding-bot attach demo-repo#128 --list    # 查看同一 PR 历史上的多个 Agent 会话
```

<details>
<summary><b>🤖 让 AI 编程助手帮你一键安装与配置</b></summary>

把下面这段提示词直接贴给 Claude Code、Antigravity (`agy`) 或 Codex：

```text
请帮我在当前机器配置 coding-bot：
1. 检查 Python >= 3.11 与 git 已安装，在仓库根目录执行 `pip install --no-deps -e .`。
2. 运行 `coding-bot check-config --config config.toml` 与 `coding-bot doctor --config config.toml`（若缺少 config.toml 则引导我运行 `coding-bot init`）。
3. 询问我这台机器是“运行 coding-bot 的中心机”还是“上报到远程 --bot-host 的开发机”，然后执行对应的 `coding-bot install git-hook`。
4. 如遇跨平台细节问题，请先查阅 docs/zh-CN/getting-started.md。
```

</details>

<details>
<summary><b>⚡ 高频指令与评论触发速查</b></summary>

**Git Issue / PR 评论语法**（`<trigger> [backend] [model] [effort] [yolo|safe] [mode] [补充说明]`）：
- `@coding-bot review deep` — 4 视角并行深度审查 + 独立 Verifier 复核
- `@coding-bot codex high fix 修一下并发竞争` — 隔离 worktree 写模式修复并推送
- `@coding-bot dev 按楼上方案实现` — 按仓库模板自动提 Draft PR
- `@coding-bot resume [job_id] 继续跑完单测` — 从断点续跑历史任务
- 零 Token 控制指令：`@coding-bot status`、`@coding-bot usage`、`@coding-bot cancel`、`@coding-bot help`

**微信 ClawBot 私聊指令**：
- `status` · `board` / `看板` · `inbox` / `消息` · `sessions` / `会话` · `usage` · `cancel` · `<仓库> #<编号> [模式] ...` · `new` / `重置`

完整指令集手册请见 [docs/zh-CN/commands.md](./docs/zh-CN/commands.md)。

</details>

<details>
<summary><b>🖥️ 跨平台支持矩阵（macOS / Linux / Windows）</b></summary>

| 平台 | 守护进程 (`run`) | Git `pre-push` Hook | 后台常驻服务 (`install service`) | 说明 |
| :--- | :---: | :---: | :--- | :--- |
| **macOS** | ✅ 完整支持 | ✅ 完整支持 | `launchd` plist | 原生支持 Keychain 与 `tmux` |
| **Linux** | ✅ 完整支持 | ✅ 完整支持 | `systemd --user` | 推荐作为 24/7 无头服务器 |
| **Windows (WSL2)** | ✅ 完整支持 | ✅ 完整支持 | `systemd --user` | Windows 上跑 24/7 守护进程首选 |
| **Windows (原生)** | ✅ 支持 | ✅ Git Bash | PowerShell 计划任务 | 自动使用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`；需安装 Git for Windows 与 OpenSSH |

各平台详细部署步骤见 [docs/zh-CN/getting-started.md](./docs/zh-CN/getting-started.md)。

</details>

<details>
<summary><b>❓ 常见问题 FAQ</b></summary>

| 现象 | 原因与解决方法 |
| :--- | :--- |
| `install git-hook` 报 SSH 检查失败 | 分布式模式写入前会强制验证 **正向 + 反向 SSH 连通性**，不通则直接失败且不修改配置。请先配好 `~/.ssh/config` 免密登录，并在中心机执行过 `pip install --no-deps -e .`；若仅需单向上报可加 `--allow-one-way`。 |
| 微信推送被拒（`ret=-2`） | 腾讯 iLink 的 `context_token` 闲置过期。未送达的高信号告警会自动进入 `pending_pushes` 离线队列，下次给微信发任意私聊即自动补发；建议同时配 `[notifications.welink]` 或 `[notifications.webhook]` 兜底。 |
| 大型 `dev`/`fix` 任务被超时中断怎么办？ | 超时会立即强杀整个 Agent 进程组、备份未提交代码为 `.patch`、记录 `session_id` 并推送告警，可直接 `@coding-bot resume <job_id>` 续跑。也可在 `[general.mode_defaults.<mode>]` 将 `timeout_sec = 0`，改为纯活跃续命（`idle_timeout_sec`）+ `max_daily_tokens` 熔断。 |
| `attach` 会不会把我正在写 PR B 的主目录切乱？ | 绝不会。只要主目录不在 PR A 分支或有未提交改动，`coding-bot attach` 会自动在 `~/.coding-bot/attach-worktrees/` 建隔离工作树（对 Claude 自动投影 JSONL + `--fork-session`），原目录毫发无损。 |

</details>

---

## 📚 详细文档

- **[快速开始与跨平台部署](./docs/zh-CN/getting-started.md)** — macOS / Linux / Windows（WSL2 与原生）及 `coding-bot install service`
- **[完整指令集手册](./docs/zh-CN/commands.md)** — CLI 全部子命令、Git 评论触发语法与 IM 私聊指令
- **[配置与安全护栏详解](./docs/zh-CN/configuration.md)** — 超时机制（`timeout_sec` / `idle_timeout_sec` / `timeout_sec = 0`）、并发锁、429 冷却、日配额与多通道
- **[PR-会话台账与跨机恢复](./docs/zh-CN/session-tracking.md)** — Local Host / 非 Bot 机 / 远程 Linux / Windows 全场景拓扑、离线备份同步与客户端适配矩阵
- **[架构与插件扩展指南](./docs/zh-CN/architecture.md)** — `register_runner_type()` / `register_channel_type()` / `register_session_adapter()` 与 SQLite WAL 设计

---

> **安全与合规说明**：请始终通过 `allowed_users` / `allowed_user_ids` 严格限制白名单用户。`coding-bot session` 绝不向远端 PR 或 Commit 写入机器名、本地路径或 session_id。个人包月订阅请仅限单人使用，24/7 无人值守守护进程建议优先选用官方无头 CLI 或按量 API Key。
