# 配置与运行安全护栏详解

[English](../configuration.md) | **简体中文**

本文详细说明 `config.toml` 中的超时机制、并发与限流控制、配额熔断以及多消息通道配置。

---

## 1. 超时机制详解（`timeout_sec` 与 `idle_timeout_sec`）

`coding-bot` 的超时按**任务模式**（`ask` / `review` / `fix` / `dev`）配置，而非按推理强度配置，由**两道独立护栏**共同组成：

| 配置项 | 默认值 | 作用说明 |
| :--- | :--- | :--- |
| `[general].default_timeout_sec` | `900`（15 分钟） | 兜底总墙钟时长上限。**设为 `0` 表示取消总时长硬切**（纯活跃续命模式）。 |
| `[general.mode_defaults.<mode>].timeout_sec` | `ask=600`、`review=900`、`debug=900`、`plan=900`、`fix=3600`、`dev=7200` | 各任务模式独立总时长上限。任一模式均可设为 `0`，只依赖 `idle_timeout_sec` + 每日配额兜底。 |
| `[general].idle_timeout_sec` | `1200`（20 分钟） | **静默卡死检测**。只要 Agent 在流式输出文字或调用工具，计时器每次收到事件都会**自动重置续命**；仅在连续 20 分钟完全无输出时触发。 |

### 超时发生时，系统实际会做什么？
1. **立刻终止整个 Agent 进程组**：通过进程组强杀（macOS/Linux 走 `SIGTERM` → `SIGKILL`；Windows 走 `taskkill /T /F`），Agent **绝不会**在后台继续偷跑烧额度或占死并发槽位。
2. **自动备份半成品改动**：写模式（`fix` / `dev`）超时前已修改但未提交的代码会自动保存为 `~/.coding-bot/patches/<job_id>.patch`。
3. **完整落账与告警通知**（不会静默丢弃）：
   - `state.db` 记为 `failed`，保留已捕获的 `session_id` 和已消耗 Token，你随时可用 `@coding-bot resume <job_id>` 从断点接着跑；
   - 更新 PR/Issue 占位评论，附上错误原因、日志路径、补丁路径和续跑指令；
   - 向微信 / WeLink / Telegram / Webhook 推送一条 `❌ 失败` 通知。

### 活跃续命模式（大型任务不设总时长硬切）
如果希望超大型 `dev` / `fix` 任务只要还在正常输出就不被固定总时长打断：

```toml
[general]
idle_timeout_sec = 1200       # 连续 20 分钟彻底无输出仍会判定卡死并强杀
max_daily_tokens = 2000000    # 每日 Token 熔断防止死循环失控烧费

[general.mode_defaults.dev]
effort = "high"
timeout_sec = 0               # 取消固定总时长上限，改为纯活跃续命
```

---

## 2. 并发控制、429 冷却与每日熔断

- **双层并发上限**：
  - `max_concurrent_jobs = 4`（全局不同 Issue/PR 并行上限）
  - `max_concurrent_write_jobs = 2`（写模式全局并行上限）
  - 针对**同一 Issue/PR** 的多个任务自动串行排队。
- **429 限流恢复器**：遇到后端限流（HTTP 429）自动进入按后端隔离的全局冷却，冷却结束后单探针恢复，并自动带 `--resume <session_id>` 续跑。
- **每日预算熔断**：可配置 `max_daily_jobs` 与 `max_daily_tokens`（`0` 为不限），以及订阅余量预警阈值 `quota_warn_threshold_pct = 15`。

---

## 3. 消息通知通道对比

| 通道 | 配置段 | 核心能力 |
| :--- | :--- | :--- |
| **微信 ClawBot** | `[weixin]` | 双向私聊指令 + 只读自由问答 + **离线补发队列**（`context_token` 过期被拒 `ret=-2` 时，最多暂存 20 条 24h 内高信号通知到 `weixin-state.json`，下次发任意微信消息自动打包补发）。 |
| **华为 WeLink** | `[notifications.welink]` | 原生群机器人 Webhook（`messageType="text"`），支持 `webhook_url_env` / `webhook_url_keychain`、超长自动分片（`max_chars = 2000`）与日志 Token 脱敏。 |
| **Telegram** | `[notifications.telegram]` | 支持原地刷新的实时状态卡片（`editMessageText`）与完成告警。 |
| **通用 Webhook** | `[notifications.webhook]` | 结构化 JSON POST，适配企微、飞书、Slack、Bark 或自建中转。 |

完整配置字段及默认值请查阅 [config.example.toml](../../config.example.toml)。
