#!/usr/bin/env bash
set -u

# Start LocalOverleaf Lite without requiring an interactive terminal.
# This file is also used by the macOS .app launcher.

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${LOCAL_OVERLEAF_PORT:-8765}"
URL="http://127.0.0.1:${PORT}"
LOG_DIR="${PROJECT_DIR}/data"
LOG_FILE="${LOG_DIR}/localoverleaf.log"
PID_FILE="${LOG_DIR}/localoverleaf.pid"

export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/TeX/texbin:${PATH:-}"

mkdir -p "$LOG_DIR"
cd "$PROJECT_DIR"

if ! PYTHON_BIN="$(command -v python3 2>/dev/null)" || [ -z "$PYTHON_BIN" ]; then
    echo "找不到 python3。请先安装 Python 3。" >&2
    exit 1
fi

is_running() {
    /usr/bin/curl --noproxy '*' -fsS --max-time 1 "${URL}/api/status" >/dev/null 2>&1
}

open_browser() {
    if [ "${LOCAL_OVERLEAF_NO_OPEN:-0}" != "1" ]; then
        /usr/bin/open "$URL"
    fi
}

if is_running; then
    open_browser
    exit 0
fi

nohup "$PYTHON_BIN" "${PROJECT_DIR}/app.py" >>"$LOG_FILE" 2>&1 </dev/null &
SERVER_PID=$!
printf '%s\n' "$SERVER_PID" >"$PID_FILE"

for _ in $(seq 1 80); do
    if is_running; then
        open_browser
        exit 0
    fi
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        break
    fi
    sleep 0.25
done

echo "LocalOverleaf Lite 启动失败，请查看日志：${LOG_FILE}" >&2
exit 1
