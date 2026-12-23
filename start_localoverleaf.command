#!/usr/bin/env bash
set -u

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec /bin/bash "${PROJECT_DIR}/start_localoverleaf.sh"
