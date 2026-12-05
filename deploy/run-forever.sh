#!/usr/bin/env zsh
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BOT_DIR="${CODING_BOT_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
CONFIG_PATH="${CODING_BOT_CONFIG:-${BOT_DIR}/config.toml}"
LOG_FILE="${CODING_BOT_LOG:-${HOME}/.coding-bot/logs/daemon.log}"
PYTHON_BIN="${CODING_BOT_PYTHON:-$(command -v python3.12 || command -v python3)}"

mkdir -p "$(dirname "$LOG_FILE")"
cd "$BOT_DIR" || exit 1

while true; do
  echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] starting coding-bot ===" >> "$LOG_FILE"
  "$PYTHON_BIN" -u -m coding_bot run --config "$CONFIG_PATH" >> "$LOG_FILE" 2>&1
  code=$?
  echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] coding-bot exited ($code), restarting in 5s ===" >> "$LOG_FILE"
  sleep 5
done
