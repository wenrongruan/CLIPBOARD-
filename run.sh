#!/usr/bin/env bash
# 共享剪贴板开发态快捷启动: ./run.sh [--appstore]
#   不带参数 → 正常调试模式（优先使用 venv，其次 .venv_appstore 或系统 python3）
#   --appstore → 模拟 App Store 沙盒环境 (IS_APPSTORE_BUILD=True)，使用 .venv_appstore

set -euo pipefail
cd "$(dirname "$0")"

if [[ "${1:-}" == "--appstore" ]]; then
  if [[ ! -x .venv_appstore/bin/python ]]; then
    echo "未找到 .venv_appstore，先运行: python3 -m venv .venv_appstore && .venv_appstore/bin/pip install -r requirements.txt" >&2
    exit 1
  fi
  export APP_SANDBOX_CONTAINER_ID=test
  shift
  exec ./.venv_appstore/bin/python main.py "$@"
fi

if [[ -x venv/bin/python ]]; then
  PYTHON_BIN="./venv/bin/python"
elif [[ -x .venv_appstore/bin/python ]]; then
  PYTHON_BIN="./.venv_appstore/bin/python"
else
  PYTHON_BIN="python3"
fi

exec "$PYTHON_BIN" main.py "$@"
