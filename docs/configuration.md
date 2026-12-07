# Configuration & Execution Safeguards

**English** | [简体中文](./zh-CN/configuration.md)

This guide explains the execution safeguards, timeout semantics, concurrency controls, and notification channels configured in `config.toml`.

---

## 1. Timeout Architecture (`timeout_sec` vs `idle_timeout_sec`)

`coding-bot` uses **two independent timeout layers** (configured per **task mode**, not per reasoning effort):

| Setting | Default | Meaning |
| :--- | :--- | :--- |
| `[general].default_timeout_sec` | `900` (15m) | Fallback total wall-clock limit per run. **Set to `0` to disable the wall-clock ceiling** (active-keepalive mode). |
| `[general.mode_defaults.<mode>].timeout_sec` | `ask=600`, `review=900`, `debug=900`, `plan=900`, `fix=3600`, `dev=7200` | Per-mode wall-clock ceiling. Set any mode to `0` to rely solely on `idle_timeout_sec` + daily quota limits. |
| `[general].idle_timeout_sec` | `1200` (20m) | **Stall / silence detector**. Automatically resets on every streaming stdout/stderr event or tool call. Fires only if the agent produces **zero output** for 20 consecutive minutes. |

### What Actually Happens When a Timeout Fires?
1. **Immediate process-tree termination**: The entire child process group is terminated (`SIGTERM` → `SIGKILL` on macOS/Linux; `taskkill /T /F` on Windows). The agent **never** keeps running silently in the background burning tokens.
2. **Uncommitted patch backup**: In write modes (`fix`/`dev`), any partial edits in the worktree are saved to `~/.coding-bot/patches/<job_id>.patch`.
3. **Full ledger & notification reporting**:
   - `state.db` marks the task `failed` and preserves its captured `session_id` and token count so you can continue right from the checkpoint via `@coding-bot resume <job_id>`.
   - The PR/Issue placeholder comment is updated with the failure summary, log path, patch backup path, and `resume` hint.
   - Out-of-band IM channels (WeChat / WeLink / Telegram / Webhook) receive a `❌ failed` alert.

### Active-Keepalive Mode (No Hard Wall-Clock Cutoff)
If you run very large `dev`/`fix` tasks and never want a healthy, actively working agent killed by a fixed clock:

```toml
[general]
idle_timeout_sec = 1200       # Still kills truly hung/stalled runs after 20m of silence
max_daily_tokens = 2000000    # Daily circuit breaker prevents runaway cost

[general.mode_defaults.dev]
effort = "high"
timeout_sec = 0               # Unlimited total wall-clock duration while actively streaming
```

---

## 2. Concurrency, Rate-Limit Cooldown & Daily Quota

- **Dual concurrency ceilings**:
  - `max_concurrent_jobs = 4` (global parallel jobs across different Issues/PRs)
  - `max_concurrent_write_jobs = 2` (parallel write-mode jobs)
  - Tasks targeting the **same Issue/PR** are automatically serialized via per-issue locks.
- **429 Rate-Limit Governor**: When a backend hits HTTP 429, `coding-bot` enters a per-backend global cooldown, probes recovery with a single job, and automatically retries with `--resume <session_id>`.
- **Daily Circuit Breakers**: Configure `max_daily_jobs` and `max_daily_tokens` (`0` = disabled) plus `quota_warn_threshold_pct = 15`.

---

## 3. Notification Channels & High-Signal Inbox

| Channel | Config Section | Highlights |
| :--- | :--- | :--- |
| **WeChat ClawBot** | `[weixin]` | Bidirectional DM commands + read-only chat + **persistent offline pending-push queue** (if `context_token` expires with `ret=-2`, up to 20 high-signal alerts are queued in `weixin-state.json` for 24h and auto-flushed on your next DM). |
| **Huawei WeLink** | `[notifications.welink]` | Native Group Robot webhook (`messageType="text"`), supports `webhook_url_env` / `webhook_url_keychain`, auto-chunking (`max_chars = 2000`), and token-redacted logs. |
| **Bark (iOS/macOS)** | `[notifications.bark]` | Supports self-hosted local `bark-server` (`http://127.0.0.1:8080`, zero open ports) + optional **AES-128/192/256-CBC end-to-end encryption** via system `openssl` (`encryption_key_env` / `encryption_key_keychain`) so Apple APNs only sees ciphertext. |
| **Telegram** | `[notifications.telegram]` | Live in-place `editMessageText` status cards + terminal alerts. |
| **Generic Webhook** | `[notifications.webhook]` | Structured JSON POST for WeCom, Feishu, Slack, Bark, or custom relays. |

---

## 4. PR Merge Alerts, Custom Comment Extractors & Daily Digest

Under `[inbox]`, `coding-bot` provides deterministic, zero-token PR lifecycle automation:

```toml
[inbox]
enabled = true
notify_pr_merged = true                  # Push concise `<repo> #<pr> merged <machine>` alerts
daily_digest_time = "19:00"              # 24-hour HH:MM trigger time (empty = disabled)
daily_digest_timezone = "Asia/Shanghai"  # IANA timezone via stdlib zoneinfo (empty = host local)
```

- **Daily PR Digest**: Fires once per local calendar day after `daily_digest_time` (persisted in `state.db` `kv_state`), listing today's merged PRs (which terminal sessions/worktrees can be closed) and open PRs with their latest blocker plus `coding-bot attach` / `resume` commands. Also triggerable anytime via `coding-bot digest [--send]` or WeChat DM `汇总` / `日报`.
- **Pluggable `CommentExtractor` Hook**: Custom CI/review bot comment parsers can subclass `coding_bot.inbox.CommentExtractor` and call `register_comment_extractor()` to deterministically `drop` noisy bot comments or `emit` structured alerts (`approval_blocked`, `review_changes`, `ci_failed`) with zero LLM tokens.

See [config.example.toml](../config.example.toml) for every supported key and default value.
