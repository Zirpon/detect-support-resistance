#!/bin/bash
# 支撑/阻力位检测 Web 应用 —— macOS 双击启动
# 放在项目根目录，双击即可在终端启动服务并自动打开浏览器

cd "$(dirname "$0")" || exit 1

PYTHON="/usr/local/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

echo "============================================================"
echo "  支撑/阻力位检测 Web 应用"
echo "  目录: $(pwd)"
echo "============================================================"
echo ""

if [ -z "$PYTHON" ]; then
  echo "[错误] 未找到 Python 3，请先安装 Python 3。"
  read -r -p "按回车关闭窗口..." _
  exit 1
fi

# 依赖自检（缺失则按 requirements.txt 安装）
if ! "$PYTHON" -c "import flask, pyarrow, pandas" >/dev/null 2>&1; then
  echo "[提示] 缺少依赖，正在安装 requirements.txt ..."
  "$PYTHON" -m pip install -r requirements.txt
  if [ $? -ne 0 ]; then
    echo "[错误] 依赖安装失败，请手动执行： $PYTHON -m pip install -r requirements.txt"
    read -r -p "按回车关闭窗口..." _
    exit 1
  fi
  echo ""
fi

# 已在运行则直接开浏览器，避免端口冲突
if lsof -nP -iTCP:5000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "[提示] 服务已经在运行，直接为你打开浏览器。"
  open "http://127.0.0.1:5000"
  sleep 2
  exit 0
fi

LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null)"

echo "正在启动服务，稍后自动打开浏览器 ..."
echo "  本机访问:   http://127.0.0.1:5000"
if [ -n "$LAN_IP" ]; then
  echo "  局域网访问: http://${LAN_IP}:5000"
fi
echo "  停止服务:  按 Ctrl+C，或双击「停止服务.command」"
echo ""

# 延迟打开浏览器（服务起来之后再开）
( sleep 3; open "http://127.0.0.1:5000" ) &

# 用 keepalive 启动：服务会脱离当前终端会话长期存活，
# 关掉这个终端窗口 / 双击「停止服务.command」都不会影响服务。
if "$PYTHON" scripts/keepalive.py start; then
  echo ""
  echo "服务已在后台运行（不受本窗口关闭影响）。"
  echo "如需停止，双击「停止服务.command」或执行："
  echo "  $PYTHON scripts/keepalive.py stop"
else
  echo "[错误] 服务启动失败，请查看 logs/server.err.log"
fi

echo ""
read -r -p "按回车关闭窗口..." _
