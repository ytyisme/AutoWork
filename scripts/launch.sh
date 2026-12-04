#!/usr/bin/env bash
# macOS / Linux 启动。只监听 127.0.0.1。
set -euo pipefail
cd "$(dirname "$0")/.."
export AUTOWORK_HOST="127.0.0.1"
if [[ -n "${AUTOWORK_PYTHON:-}" ]]; then
  if [[ ! -x "$AUTOWORK_PYTHON" ]]; then
    echo "AUTOWORK_PYTHON 无法执行：$AUTOWORK_PYTHON" >&2
    exit 1
  fi
  exec "$AUTOWORK_PYTHON" -m autowork "$@"
fi
if command -v python3 >/dev/null 2>&1; then
  exec python3 -m autowork "$@"
fi
exec python -m autowork "$@"
