# PR-会话溯源台账与跨机恢复指南

[English](../session-tracking.md) | **简体中文**

提完 PR 后不必再开着一堆终端窗口守会话。通过 `coding-bot` 的 PR-会话台账，你可以推完代码立刻切去写下一个需求，只有当 CI 报错或 Review 打回时再一键回到原上下文——全程**零模型调用**、**零 Token 消耗**、且**绝不向远程仓库泄漏任何本机或会话元数据**。

---

## 1. 工作原理（三阶段纯脚本闭环）

1. **`git push` 通用采集（平台无关）**：
   - 全局链式 `pre-push` hook（`~/.coding-bot/hooks/pre-push`）自动根据运行时环境变量、进程树与本地会话文件识别客户端（`claude-cli`、`claude-ide`、`agy-cli`、`agy-ide`、`codex-cli`、`cursor-ide`、`vscode-ide`、`manual`）；
   - 同时提取可恢复的 `session_id` 与人类可读的 `session_name`（如 Claude 的 `custom-title` / `ai-title`、Agy 会话标题、Codex 首条提问或 IDE 的最新 commit subject）；
   - **链式兼容**：自动执行各仓库原有的 `.git/hooks/pre-push`（如 `husky`、`pre-commit` 或自定义防泄漏钩子）并透传退出码，绝不覆盖。
2. **本机优先备份（Local-First）+ 幂等同步中心机**：
   - **中心机本机（`--mode local`）**：直接写入 `~/.coding-bot/state.db`（SQLite WAL）；
   - **其他开发机（`--mode ssh`）**：**先同步写入本机备份库 `~/.coding-bot/local-sessions.db`**（`synced_at = NULL`），再短超时推送至中心机（绝不卡住 `git push`）；
   - 若当时 SSH 断联或网络波动，记录稳稳保存在本机备份库中，查询时自动降级展示本机备份，下次推送或执行 `coding-bot session sync` 时按唯一键幂等补发给中心机。
3. **PR 号自动回填与告警卡片联动**：
   - Push 时通常还没有 PR 号，台账先按 `UNIQUE(repo_slug, branch)` 落在 `tracked_branches` 主表，并把不同机器/Agent 的贡献以 1:N 记录在 `branch_sessions`（含 `created_at`、`updated_at`、`push_count`）；
   - `InboxWatcher` 轮询 open PR 时自动按 `(repo_slug, branch)` 回填 `pr_number` / `pr_title` / `pr_url`，保证 `UNIQUE(repo_slug, pr_number)` 严格唯一；
   - 推送 CI 失败或 Review 告警时，自动在卡片末尾附上 `来源会话` 与 `coding-bot attach <repo>#<pr>` 恢复命令。

---

## 2. 全部部署拓扑场景

### 场景 A：本机即中心机（Local Host == Bot Host）
单机使用，或在常驻运行 `coding-bot` 的主机（如 `bot-server` / Mac mini）上直接开发：

```bash
coding-bot install git-hook --label bot-server
```
- 生成 `~/.coding-bot/hook.toml`（`report_mode = "local"`），直写本地 `state.db`，零 SSH 开销。

### 场景 B：非 Bot 开发机（如笔记本）→ 中心机
平时在 `dev-laptop`（如 MacBook Air）写代码，`coding-bot` 常驻在 `bot-server`：

```bash
# 前提：两台机器 ~/.ssh/config 已配好免密 SSH 别名，且中心机已安装 coding-bot
coding-bot install git-hook --bot-host bot-server --label dev-laptop
```
- 安装前**强制运行双向 SSH 预检**：正向（`dev-laptop → bot-server` 调 `session ping`）+ 反向（`bot-server → dev-laptop` 测 `ssh true`）；
- **任意一方向不通则直接失败退出，绝不写入 `hook.toml` 或改动全局 Git 配置**（如只需单向上报不做反向 attach，可显式加 `--allow-one-way`）。

### 场景 C：远程 Linux 开发机 → 中心机
```bash
coding-bot install git-hook \
  --bot-host bot-server \
  --label dev-linux \
  --ssh-target dev@10.0.0.8
```

### 场景 D：Windows 开发机（Git Bash / WSL2）→ 中心机
```powershell
# 确保已安装 Git for Windows 与 OpenSSH，且 `ssh bot-server` 免密可用
coding-bot install git-hook --bot-host bot-server --label win-desktop
```

---

## 3. Worktree 安全隔离与多客户端恢复矩阵

执行 `coding-bot attach demo-repo#128` 时：
- **异机产出的会话**（`session.host_id != 本机`）：自动 `ssh -t <ssh_target> "python3 -m coding_bot session attach ... --local-only"` 跳回原机恢复；
- **主目录已切去写 PR B（或有未提交改动）**：**绝不在原地执行 `git checkout`**，而是自动在 `~/.coding-bot/attach-worktrees/<repo>-pr-<num>` 创建或复用独立 worktree（PR 关闭后由 `coding-bot gc` 自动回收）。

| 客户端 | 识别信号 | `session_name` 来源 | 独立 Worktree 恢复策略 |
| :--- | :--- | :--- | :--- |
| `claude-cli` | `CLAUDECODE=1` / `claude` 进程树 | `custom-title` → `ai-title` → 首条提问 | 自动把 `<id>.jsonl` 投影到新 worktree 对应项目目录 + `claude --resume <id> --fork-session` |
| `claude-ide` | `CLAUDECODE=1` + IDE 环境（VS Code / Cursor） | 共用 Claude JSONL `custom-title` / `ai-title` | 记录标题便于在 IDE 侧边栏秒搜（若存在 `session_id` 也支持 CLI 接管） |
| `agy-cli` | `ANTIGRAVITY_AGENT=1` / `ANTIGRAVITY_CONVERSATION_ID` / `antigravity` 进程树 | `agy conversations list` 标题 → transcript 首条提问 | `agy --resume <id>`（独立 worktree 自动带 `-i` 提示当前目录变更） |
| `codex-cli` | `CODEX_THREAD_ID` / `CODEX_SESSION` / `codex` 进程树 | Rollout JSONL 首条提问 | `codex resume <id>` |
| `cursor-ide` / `vscode-ide` / `manual` | `TERM_PROGRAM` / `CODING_BOT_CLIENT` | `CODING_BOT_SESSION_NAME` → 最新 commit subject → 分支名 | 输出隔离 worktree 目录与 `session_name`，供在 IDE 快速定位 |

> **1 个会话产出多个 PR**：若未 `/clear` 在同一会话连续提交了 PR A 和 PR B，`attach` 会自动检测到共享会话并给出提示，结合独立 worktree / `--fork-session` 隔离修复。
