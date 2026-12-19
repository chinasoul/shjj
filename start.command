#!/bin/bash
# macOS 双击启动：首次会自动建 .venv、装依赖，之后自动打开浏览器
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "没有找到 Python，请从 https://www.python.org/downloads/ 安装 Python 3.12–3.14 后再双击本文件。"
  read -n 1 -s -r -p "按任意键关闭…"
  exit 1
fi
python3 app.py
rc=$?
if [ $rc -ne 0 ] && [ $rc -ne 130 ]; then
  read -n 1 -s -r -p "程序已退出（$rc），按任意键关闭…"
fi
