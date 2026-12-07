# 完整指令集手册（`coding-bot`）

[English](../commands.md) | **简体中文**

涵盖全部 CLI 子命令、Git Issue/PR 评论触发语法以及双向 IM 私聊指令。

---

## 1. 安装、初始化与体检指令

| 指令 | 用途 | 常用示例 |
| :--- | :--- | :--- |
| `coding-bot init` | 交互式生成 `config.toml`（可加 `--defaults` 跳过问答） | `coding-bot init --output config.toml` |
| `coding-bot check-config` | 校验 `config.toml` 语法与约束 | `coding-bot check-config --config config.toml` |
| `coding-bot doctor` | 全栈体检：`git`、CLI 路径（支持 `~`）、API Key、Gitea/GitHub 凭据、本地仓库、WeChat/WeLink 与 `hook.toml` | `coding-bot doctor --config config.toml` |
| `coding-bot install git-hook` | 安装全局链式 `pre-push` hook + `~/.coding-bot/hook.toml`（自动推断 `local`/`ssh`，分布式模式写入前强制双向 SSH 预检） | 见下方全场景示例 |
| `coding-bot install service` | 跨平台生成后台常驻服务配置（macOS `launchd` / Linux `systemd` / Windows 计划任务） | `coding-bot install service --platform auto --config config.toml` |
| `coding-bot weixin-login` | 终端扫码绑定个人微信 ClawBot | `coding-bot weixin-login --config config.toml` |
| `coding-bot test-notify` | 发送测试通知验证已配置的消息通道 | `coding-bot test-notify --config config.toml` |

> **向后兼容别名**：旧指令 `coding-bot session install-hook`（等价于 `install git-hook`）与 `coding-bot render-plist`（等价于 `install service --platform macos`）继续保留可用。

### `coding-bot install git-hook` 全场景示例

```bash
# 场景 A：本机即中心机（Local Host == Bot Host，单机或常驻中心守护机）
coding-bot install git-hook --label bot-server

# 场景 B：非 Bot 开发机（MacBook / Linux / Windows）上报到中心机
# （传 --bot-host 自动推断 --mode ssh，--ssh-target 默认等于 --label）
coding-bot install git-hook --bot-host bot-server --label dev-laptop

# 场景 C：远程 Linux 开发机（SSH 别名与展示标签不同时显式指定）
coding-bot install git-hook --bot-host bot-server --label dev-linux --ssh-target dev@10.0.0.8

# 场景 D：仅单向上报（暂不配置反向 SSH attach 时显式放行）
coding-bot install git-hook --bot-host bot-server --label edge-box --allow-one-way

# 场景 E：无参数交互式安装（记不住参数直接敲）
coding-bot install git-hook
```

---

## 2. 运行与日常运维指令

| 指令 | 用途 | 常用参数 |
| :--- | :--- | :--- |
| `coding-bot run` | 启动 24/7 轮询、Inbox 监听、消息通道与生命周期 GC | `--config config.toml`、`-v` |
| `coding-bot poll-once` | 执行一次轮询、排空任务队列后退出 | `--config config.toml` |
| `coding-bot board` | 查看实时任务看板（PR 状态、合并冲突、CI 与 Review 卡点） | `--days 14`、`--limit 30`、`--json`、`--no-remote` |
| `coding-bot inbox` | 查看最近高信号告警或立刻触发一次 Inbox 轮询 | `--poll`、`--limit 15`、`--json` |
| `coding-bot digest` | 零 Token 生成今日 PR 汇总（已合入可清理清单 + 未合入 PR 续跑指令），支持按状态/仓库筛选，加 `--send` 立即推送 | `--state all\|open\|merged`、`--repo my-repo`、`--host dev-laptop`、`--send` |
| `coding-bot usage` | 查看今日 Token 消耗与 `agy` 订阅配额余量 | `--config config.toml` |
| `coding-bot gc` | 手动执行一次生命周期清理（已关闭 PR 会话、日志、attach worktree） | `--config config.toml` |
| `coding-bot parse` | 本地测试评论触发解析 | `--repo org/repo --author alice "@coding-bot review"` |

---

## 3. PR-会话台账与跨机恢复指令

| 指令 | 用途 | 常用示例 |
| :--- | :--- | :--- |
| `coding-bot sessions` | `coding-bot session list` 的快捷方式——查看已登记的 PR/分支会话台账（每个 PR 默认只展示最近一次活跃会话） | `coding-bot sessions --prs --mine`（只看从当前本机推过的 PR）<br>`coding-bot sessions --prs --open --mine`（只看本机未关闭 PR）<br>`coding-bot sessions --host dev-laptop --limit 20` |
| `coding-bot watch` | 局域网/本机零 Token 实时终端 & `tmux` 监听流（同步 PR 合入/关闭/推送 + 实时 Inbox 告警明细，断网自动重连补漏；`--notify` 开启 macOS/Linux 原生桌面弹窗） | `coding-bot watch --notify`<br>`coding-bot watch --mine --interval 15`<br>`coding-bot watch --repo my-repo --recent-events 5`<br>`coding-bot watch --once` |
| `coding-bot session sync` | 手动将本机离线备份（`~/.coding-bot/local-sessions.db`）中未同步记录补发给中心机 | `coding-bot session sync` |
| `coding-bot session prune` | 清理本地单测临时仓或非分支 ref 产生的历史垃圾记录 | `coding-bot session prune` |
| `coding-bot attach <目标>` | 一键恢复产出该 PR/分支的原会话（主目录切走/脏时自动建隔离 worktree；异机自动 `ssh -t` 跳转） | `coding-bot attach demo-repo#128`<br>`coding-bot attach demo-repo#128 --list`<br>`coding-bot attach demo-repo#128 --dry-run`<br>`coding-bot attach demo-repo#128 --worktree`<br>`coding-bot attach demo-repo#128 --session-id 845bc7` |
| `coding-bot session ping` | 检测本机或中心台账库连通性 | `coding-bot session ping --db ~/.coding-bot/state.db` |

---

## 4. Git Issue / PR 评论触发语法

```text
<trigger> [backend] [model] [effort] [yolo|safe] [mode] [自然语言补充...]
```

| 模式 | 权限级别 | 行为说明 |
| :--- | :--- | :--- |
| `ask` *（默认）* | 只读沙箱 | 围绕代码库或 PR 回答问题，不改文件 |
| `review` | 只读沙箱 | 结构化代码审查（`review deep` 启动 4 视角并行审查 + 独立 Verifier 复核） |
| `debug` | 只读沙箱 | 定位 Bug、Panic 或 CI 失败根因 |
| `plan` | 只读沙箱 | 输出架构/实现方案，不改代码 |
| `fix` | 写模式（隔离 worktree） | 修复缺陷或 Review 意见并推送至 PR 分支（受 `protected_branches` 保护） |
| `dev` *（别名 `do`）* | 写模式（隔离 worktree） | 实现需求并按仓库 PR 模板自动创建 Draft PR |
| `resume` *（别名 `continue`）* | 继承原任务模式 | 续跑历史任务会话（`@coding-bot resume [job_id] ...`） |
| `status` / `usage` / `cancel` / `help` | 零 Token | 即时守护进程状态查询与取消控制 |

---

## 5. 微信 ClawBot 双向私聊指令

| 私聊消息 | 效果 |
| :--- | :--- |
| `status` | 查看运行中与最近任务、今日 Token 消耗 |
| `board` / `看板` `[天数]` | 实时任务看板摘要 |
| `inbox` / `消息` `[条数]` | 查看最近高信号提醒 |
| `sessions` / `会话` `[pr] [open] [机器名] [条数]` | 零 Token 查询 PR/分支会话台账（支持 `会话 pr open`、`会话 dev-laptop` 等组合过滤） |
| `digest` / `汇总` / `日报` `[open\|merged] [仓库] [机器名]` | 零 Token 查看今日已合入可关闭清单与待处理 PR 续跑指令（如 `日报 open`、`日报 merged my-repo`） |
| `usage` | 查看今日 Token 与订阅配额余量 |
| `cancel [仓库] #<编号>` | 取消正在运行的任务 |
| `<仓库> #<编号> [模式] [说明]` | 手机端直接向 Git 平台派发任务 |
| `new` / `重置` | 清空只读自然语言自由对话上下文 |
| *（直接发自然语言）* | 本地代码库只读问答（需 `chat_enabled = true`） |
