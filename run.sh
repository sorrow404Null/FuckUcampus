#!/usr/bin/env bash
# U校园多线程工具 —— 一键入口（自动初始化虚拟环境并安装依赖）
set -e
cd "$(dirname "$0")"

PY="./.venv/bin/python"
if [ ! -x "$PY" ]; then
  python3 -m venv .venv
  ./.venv/bin/pip -q install -r requirements.txt
fi

exec "$PY" src/cli.py "$@"
