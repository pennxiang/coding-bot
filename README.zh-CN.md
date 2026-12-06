# coding-bot

[English](README.md) | 简体中文

面向个人与小团队的 24/7 Git 编程 Agent 守护进程，**零外部 Python 第三方依赖**（Python 3.11+ 纯标准库）。

`coding-bot` 将 **Git 托管平台**（Gitea / GitHub）、**AI 编程执行器**（官方无头 CLI 与直连 HTTP API Runner）、**消息通知通道**（微信 ClawBot / WeLink / Telegram / Webhook）与 **PR-会话溯源台账** 融为一体，把你的注意力从“盯多个终端会话”彻底解放为“只盯 PR 与高信号告警”。

---

## 架构总览

```text
  GitHub / Gitea（PR / Issue / Review / CI）      各开发机（全局链式 pre-push hook）
                 │                                              │
                 ▼                                              ▼
      ┌──────────────────────────────────────────────────────────────┐
      │                   coding-bot 守护进程（SQLite WAL）           │
      │  • 评论触发引擎              • 高信号 Forge Inbox 监听        │
      │  • 隔离 Git Worktree 沙箱    • PR ↔ 会话台账与离线备份同步     │
      │  • 按 Issue 串行 / 全局并发   • 生命周期 GC 与每日配额熔断     │
      └──────────────┬───────────────────────────────┬───────────────┘
                     │                               │
                     ▼                               ▼
     可插拔 Agent 执行器                       可插拔消息通道
     • 无头 CLI：agy / claude / codex          • 微信 ClawBot（双向指令 + 离线补发队列）
     • 直连 API：openai_api / anthropic_api    • 华为 WeLink 群机器人 / Telegram / Webhook
     • 自定义扩展：register_runner_type()       • 自定义扩展：register_channel_type()
```

---

## 核心能力

### 1. Git 平台自动化（Gitea & GitHub）
- **严格白名单安全控制**：仅允许 `allowed_users` 名单内的用户在匹配 `triggers` 前缀（如 `@coding-bot`）时触发任务。
- **Gitea & GitHub 双平台适配**：支持 GitHub（`gh auth token` / PAT / GitHub Enterprise）与 Gitea（兼容旧版 REST API v1、`/gitea` 子路径部署以及 `tea` CLI 登录态）。
- **本地仓库复用与跨仓工作区**：支持 `local_path` 复用本地仓库对象库并以独立 `git worktree` 运行——零重复克隆、零污染当前工作目录；支持通过 `workspace_roots` 自动发现同级仓库，实现跨仓只读分析与联动 Draft PR。
- **分级权限与失败保护**：只读模式（`ask`、`review`、`debug`、`plan`）默认沙箱运行；写模式（`fix`、`dev`）始终受 `protected_branches` 保护，失败自动备份 `.patch` 补丁，并支持 `post_push_cmd` / `post_push_comment` 推后钩子。
- **高并发与长任务韧性**：不同 Issue/PR 并行、同一 Issue 串行；支持实时流式日志、429 限流全局冷却 + 自动 `--resume` 重试、静默卡死检测，以及 Issue/PR 关闭后的自动会话与日志 GC。

### 2. 双模式 Agent 执行器与提示词体系
- **官方无头 CLI**：内置 `agy`、`claude`、`codex`（支持可选 `api_key_env` / `api_key_keychain` / `base_url` / 自定义 `env` 注入）。
- **零依赖 HTTP API 执行器**：内置 `type = "openai_api"`（兼容 OpenAI、DeepSeek、Qwen、OpenRouter、LiteLLM、vLLM 等）与 `type = "anthropic_api"`，自带沙箱读写工具循环、本地会话续跑与 Token 统计。
- **可覆盖的内置提示词**：内置多视角并行深度审查（`review deep`）与各模式提示词，可通过 `prompts_dir` 外部覆盖而无需改源码。

### 3. 统一消息通道与高信号 Forge Inbox（零 Token）
- **高信号 Inbox 监听（`[inbox]`）**：过滤 GitHub/Gitea 海量噪音，仅推送与你直接相关的关键事件（你的 PR/Issue、指派给你、邀请 Review、Bot 参与过的单子以及 `@提及`）：
  - 将 PR Review 结论与行内 diff 评论聚合为一张精简卡片；
  - CI 失败立即推送（兼容 Commit Status、GitHub Check Runs 与 CI 机器人评论），全部通过则防抖汇总为一条；
  - 支持可选跨仓 GitHub `/notifications` 监听。
- **统一消息通道插件层（`coding_bot/channels/`）**：
  - **个人微信 ClawBot（`[weixin]`）**：纯标准库实现腾讯 iLink Bot 协议（`coding-bot weixin-login` 扫码绑定），支持双向私聊指令（`status`、`board`/`看板`、`inbox`/`消息`、`sessions`/`会话`、`usage`、`cancel`、`<仓库> #<编号> ...`）、只读自然语言查代码，以及**离线补发队列**（`context_token` 过期被拒时自动暂存，下次发任意微信消息即自动补发摘要）。
  - **华为 WeLink 群机器人（`[notifications.welink]`）**：标准文本推送、超长自动分片、Webhook Token 日志脱敏。
  - **Telegram（`[notifications.telegram]`）**：支持原地刷新的进度卡片与告警。
  - **通用 Webhook（`[notifications.webhook]`）**：面向企微、飞书、Slack、Bark 或自建中转服务的结构化 JSON 推送。
- **内置任务看板（`coding-bot board`）**：聚合 SQLite 任务记录与实时 PR 合入状态、合并冲突、CI 与 Review 状态，一眼定位卡点。

### 4. PR ↔ 会话溯源台账与安全跨机恢复（零 Token）
提完 PR 即可放心关掉终端或切去写下一个需求，等 CI 报错或 Review 打回时再一键回到原上下文：
- **通用链式 Git `pre-push` Hook（`coding-bot session install-hook`）**：每次 `git push` 自动记录 `(repo_slug, branch, host_id, ssh_target, client_id, session_id, session_name, cwd)`——先写入本机离线备份库（`~/.coding-bot/local-sessions.db`），再幂等同步至中心 `coding-bot` 机（`state.db`），同时自动链式调用单仓原有 `.git/hooks/pre-push` 绝不覆盖。
- **PR 自动回填与告警联动**：`InboxWatcher` 轮询 open PR 时自动按 `(repo_slug, branch)` 回填 `pr_number` / `pr_title` / `pr_url`，并在 CI 失败 / Review 告警卡片中直接附上来源机器、会话标题及 `coding-bot attach <repo>#<pr>` 恢复命令。
- **可插拔 `SessionAdapter` 体系**：内置 `claude-cli`、`claude-ide`、`agy-cli`、`agy-ide`、`codex-cli` 以及通用 IDE/手工兜底（`cursor-ide`、`vscode-ide`、`manual`），自动提取可读的 `session_name`。
- **独立 Worktree 隔离 + 跨机 SSH 跳转**：若原仓库目录已切到别的分支或有未提交改动，`coding-bot attach` 自动在 `~/.coding-bot/attach-worktrees/` 建隔离工作树（对 Claude 自动投影 JSONL 并 `--fork-session`），绝不打断进行中的其他 PR；若 PR 来自另一台机器，则自动 `ssh -t` 跳回原机恢复。

---

## 快速开始

### 1. 环境准备
- Python 3.11+（无需 `pip install` 任何第三方包）
- `git`
- 至少一个 Agent 后端：已安装的命令行工具（`agy`、`claude`、`codex`）**或** HTTP API Key（`openai_api` / `anthropic_api`）

### 2. 生成并校验配置
```bash
# 交互式生成配置（或直接复制 config.example.toml 为 config.toml）
python3 -m coding_bot init --output config.toml

# 校验配置语法、凭据、可执行文件与本地仓库
python3 -m coding_bot check-config --config config.toml
python3 -m coding_bot doctor --config config.toml
```

### 3. 本地自测
```bash
python3 -m coding_bot -v poll-once --config config.toml
python3 -m coding_bot board --config config.toml
python3 -m coding_bot inbox --config config.toml --poll
python3 -m coding_bot test-notify --config config.toml
```

### 4. 24/7 常驻运行
```bash
# 方式 A：macOS launchd（开机自启）
mkdir -p ~/.coding-bot/logs
python3 -m coding_bot render-plist --config config.toml \
  --output ~/Library/LaunchAgents/com.user.coding-bot.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.coding-bot.plist

# 方式 B：tmux 后台自拉起循环（适合无头 SSH 服务器）
tmux new-session -d -s coding-bot zsh deploy/run-forever.sh
```

---

## 指令与用法速查

### Git Issue / PR 评论触发语法
```text
<trigger> [backend] [model] [effort] [yolo|safe] [mode] [自然语言补充...]
```

示例（假设 `triggers = ["@coding-bot"]`）：
- `@coding-bot agy neon high review`
- `@coding-bot review deep`（4 视角并行深度审查 + 独立 Verifier 复核）
- `@coding-bot review security perf`
- `@coding-bot codex high fix 修一下这里的并发竞争`
- `@coding-bot claude opus max plan 给这个需求出个实现方案`
- `@coding-bot debug 为什么重连时会 panic？`
- `@coding-bot dev 按楼上方案实现`（按仓库 PR 模板自动创建 Draft PR）
- `@coding-bot resume [job_id] 继续完成剩余单测`
- `@coding-bot 这个 PR 改了什么？`（默认只读 `ask` 模式）
- 零 Token 控制指令：`@coding-bot status`、`@coding-bot usage`、`@coding-bot cancel`、`@coding-bot help`

### PR-会话台账 Hook 与跨机恢复
```bash
# 1. 在运行 coding-bot 的中心机器上安装（本机直写 state.db）：
python3 -m coding_bot session install-hook --label bot-server --ssh-target bot-server --mode local

# 2. 在其他开发机上安装（安装前自动校验正向 + 反向 SSH 连通性）：
python3 -m coding_bot session install-hook --label dev-laptop --ssh-target dev-laptop --mode ssh --bot-host bot-server

# 3. 速查台账 / 补发离线记录 / 一键恢复原会话现场：
python3 -m coding_bot session list
python3 -m coding_bot session sync
python3 -m coding_bot attach my-repo#123             # 本机安全 worktree 恢复或 ssh -t 跳原机
python3 -m coding_bot attach my-repo#123 --list      # 查看该 PR 历史所有 Agent 会话
python3 -m coding_bot attach my-repo#123 --dry-run   # 仅预览目录与命令，不直接执行
```

### 微信 ClawBot 双向指令
给绑定的 ClawBot 发送私聊即可控制：
- `status` — 查看运行中与最近任务、今日 Token 消耗
- `board` / `看板` `[天数]` — 查看 PR 状态、合并冲突与 CI/Review 卡点
- `inbox` / `消息` `[条数]` — 查看最近精选提醒
- `sessions` / `会话` `[条数]` — 查看已登记的 PR/分支会话台账
- `usage` — 查看今日 Token 与订阅配额余量
- `cancel [仓库] #<编号>` — 取消运行中任务
- `<仓库> #<编号> [mode] [说明]` — 手机端远程派发任务
- `new` / `重置` — 清空只读自然语言自由对话上下文

---

## 可扩展插件体系

核心流程与具体厂商、IM 和工具完全解耦，均可通过注册表无缝扩展：
- **自定义执行器**（`coding_bot/runners/`）：`register_runner_type("my_harness", factory)`
- **自定义消息通道**（`coding_bot/channels/`）：`register_channel_type("my_im", factory)` / `unregister_channel_type(name)`
- **自定义会话适配器**（`coding_bot/sessions/adapters/`）：`register_session_adapter(MyAdapter())`
- **外部提示词覆盖**：在 `config.toml` 配置 `prompts_dir = "~/.coding-bot/prompts"` 并放置同名相对路径文件（如 `review/quality.md`）即可覆盖内置模板。

---

## 安全与厂商合规说明

- **严格单人/白名单隔离**：务必通过 `allowed_users` 和 `allowed_user_ids` 限制触发权限。
- **不污染远程仓库**：`coding-bot session` 绝不向 commit message 或远端 PR 正文写入机器名、路径或 session_id，所有台账仅保存在你的私有 SQLite 库中。
- **厂商合规提示**：个人包月订阅请严格限于个人单用户使用；24/7 无头守护进程或消息机器人优先选用官方允许的无头 CLI 或按量计费 API Key，避免将个人消费级 OAuth 订阅接入第三方自动化工具。
