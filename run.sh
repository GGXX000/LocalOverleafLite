#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/Library/TeX/texbin:$PATH"
cd "$APP_DIR"
exec python3 dev_server.py
