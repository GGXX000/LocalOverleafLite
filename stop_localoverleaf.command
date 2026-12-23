#!/usr/bin/env bash
set -u

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="${PROJECT_DIR}/data/localoverleaf.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "没有找到 LocalOverleaf Lite 的启动记录。"
    exit 0
fi

SERVER_PID="$(sed -n '1p' "$PID_FILE")"
if ! [[ "$SERVER_PID" =~ ^[0-9]+$ ]]; then
    rm -f "$PID_FILE"
    echo "启动记录无效，已清理。"
    exit 0
fi

SERVER_COMMAND="$(ps -p "$SERVER_PID" -o command= 2>/dev/null || true)"
if [[ "$SERVER_COMMAND" == *"${PROJECT_DIR}/app.py"* ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    for _ in $(seq 1 20); do
        if ! kill -0 "$SERVER_PID" 2>/dev/null; then
            break
        fi
        sleep 0.25
    done
    echo "LocalOverleaf Lite 已停止。"
else
    echo "没有找到由启动器运行的服务，未停止其他进程。"
fi

rm -f "$PID_FILE"
