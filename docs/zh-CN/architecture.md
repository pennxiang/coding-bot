# 架构设计与插件扩展指南

[English](../architecture.md) | **简体中文**

`coding-bot` 围绕 **零外部依赖**、**SQLite WAL** 与 **三套解耦插件注册表** 设计，方便开源社区及企业内源分支在不修改核心守护进程代码的前提下自由增删扩展。

---

## 1. 模块结构总览

```text
coding_bot/
├── cli.py                 # 顶层薄路由（`run`、`install`、`board`、`inbox`、`sessions`、`attach` 等）
├── config.py              # 严格 TOML 配置校验与凭据解析（环境变量 / macOS Keychain / CLI 登录态）
├── daemon.py              # 24/7 轮询主循环、按 Issue 串行锁、429 冷却器与通道无关消息分发
├── store.py               # SQLite WAL 核心状态库（`cursors`、`tasks`、`inbox_events`、`kv_state`）
├── platform_utils.py      # 隔离的跨平台工具层（Windows vs POSIX 进程组强杀与进程树探测）
├── inbox.py               # 高信号 Forge Inbox 监听器 + PR-会话自动回填与告警卡片增强
├── board.py               # 实时任务看板（聚合 SQLite 历史与远端 PR/CI/Review 状态）
├── gc.py                  # Issue/PR 关闭后的生命周期自动回收（会话、日志、临时 ref、attach worktree）
├── providers/             # Git 平台抽象层（`gitea.py`、`github.py`）
├── runners/               # Agent 执行器层（`agy.py`、`claude.py`、`codex.py`、`api.py`）
├── channels/              # 统一消息通道层（`weixin.py`、`welink.py`、`telegram.py`、`webhook.py`）
└── sessions/              # PR-会话台账、Local-First 同步、全局链式 hook、attach 编排与 `adapters/`
```

---

## 2. 三套可插拔注册表

### A. 自定义 Agent 执行器（`coding_bot/runners/`）
```python
from coding_bot.runners import register_runner_type

register_runner_type("my_harness", lambda cfg, work_root: MyHarnessRunner(cfg, work_root))
```

### B. 自定义消息通道（`coding_bot/channels/`）
```python
from coding_bot.channels import register_channel_type, unregister_channel_type

register_channel_type("feishu", build_feishu_channel)
# 下游内源发行版也可按需卸载内置通道：
unregister_channel_type("telegram")
```

### C. 自定义会话适配器（`coding_bot/sessions/adapters/`）
```python
from coding_bot.sessions import register_session_adapter

register_session_adapter(MyCustomCliAdapter())
```

---

## 3. 并发安全与 SQLite WAL 加固

- `StateStore`（`state.db`）与 `SessionLedger`（`state.db` / `local-sessions.db`）统一启用：
  ```sql
  PRAGMA journal_mode=WAL;
  PRAGMA synchronous=NORMAL;
  PRAGMA busy_timeout=5000;
  PRAGMA foreign_keys=ON;
  ```
- 信号退出（`SIGINT`/`SIGTERM`）仅置位 `daemon.request_stop()`，绝不在信号回调里关闭 SQLite；由 `run_forever()` 主循环退出后在 `finally` 中幂等执行 `stop()`。
- 所有子进程均在独立进程组启动（POSIX `start_new_session=True` / Windows `CREATE_NEW_PROCESS_GROUP`），超时或取消时按进程树彻底回收，杜绝僵尸进程与孤儿进程。
