# Architecture & Plugin Extensibility

**English** | [简体中文](./zh-CN/architecture.md)

`coding-bot` is structured around **zero external dependencies**, **SQLite WAL**, and **three decoupled plugin registries** so downstream distributions can add or remove integrations without touching core daemon code.

---

## 1. Module Map

```text
coding_bot/
├── cli.py                 # Thin top-level CLI router (`run`, `install`, `board`, `inbox`, `sessions`, `attach`, ...)
├── config.py              # Strict TOML config parser & secret resolvers (env / macOS Keychain / CLI auth)
├── daemon.py              # 24/7 polling loop, per-issue serialization, 429 governor, channel dispatcher
├── store.py               # SQLite WAL state store (`cursors`, `tasks`, `inbox_events`, `kv_state`)
├── platform_utils.py      # Isolated Windows vs POSIX process-group & ancestry helpers
├── inbox.py               # High-signal Forge Inbox Watcher + PR-to-session backfilling & alert enrichment
├── board.py               # Live Task Board aggregating SQLite history + remote PR/CI/review states
├── gc.py                  # Issue/PR-close lifecycle GC (sessions, logs, temp PR refs, attach worktrees)
├── providers/             # Git Forge abstraction (`gitea.py`, `github.py`)
├── runners/               # Agent execution backends (`agy.py`, `claude.py`, `codex.py`, `api.py`)
├── channels/              # Unified messaging channels (`weixin.py`, `welink.py`, `telegram.py`, `webhook.py`)
└── sessions/              # PR-to-session ledger, Local-First sync, chained hook, attach & `adapters/`
```

---

## 2. Three Plugin Registries

### A. Custom Agent Runner (`coding_bot/runners/`)
```python
from coding_bot.runners import register_runner_type

register_runner_type("my_harness", lambda cfg, work_root: MyHarnessRunner(cfg, work_root))
```

### B. Custom Messaging Channel (`coding_bot/channels/`)
```python
from coding_bot.channels import register_channel_type, unregister_channel_type

register_channel_type("feishu", build_feishu_channel)
# Downstream distributions can also disable built-in channels cleanly:
unregister_channel_type("telegram")
```

### C. Custom Session Adapter (`coding_bot/sessions/adapters/`)
```python
from coding_bot.sessions import register_session_adapter

register_session_adapter(MyCustomCliAdapter())
```

---

## 3. Concurrency & SQLite WAL Design

- Both `StateStore` (`state.db`) and `SessionLedger` (`state.db` / `local-sessions.db`) initialize with:
  ```sql
  PRAGMA journal_mode=WAL;
  PRAGMA synchronous=NORMAL;
  PRAGMA busy_timeout=5000;
  PRAGMA foreign_keys=ON;
  ```
- Signal handling (`SIGINT`/`SIGTERM`) sets `daemon.request_stop()` without touching SQLite inside the signal callback; `run_forever()` drains cleanly and executes idempotent `stop()` in its `finally` block.
- Subprocesses always spawn in isolated process groups (`start_new_session=True` on POSIX; `CREATE_NEW_PROCESS_GROUP` on Windows) and are reclaimed via full process-tree termination on timeout or cancellation.
