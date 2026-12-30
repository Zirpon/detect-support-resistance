#!/bin/bash
# 支撑/阻力位检测 Web 应用 —— macOS 双击停止
# 关掉监听 5000 端口的服务进程（debug 模式会有多个 PID）

echo "============================================================"
echo "  停止支撑/阻力位检测服务"
echo "============================================================"
echo ""

PYTHON="/usr/local/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

# 优先用 keepalive 停止（能一并清理 pid 文件与脱离会话的进程）
if [ -n "$PYTHON" ] && [ -f "$(dirname "$0")/scripts/keepalive.py" ]; then
  "$PYTHON" "$(dirname "$0")/scripts/keepalive.py" stop 2>/dev/null
fi

PIDS="$(lsof -nP -iTCP:5000 -sTCP:LISTEN -t 2>/dev/null)"

if [ -z "$PIDS" ]; then
  echo "[提示] 没有发现正在运行的服务（5000 端口空闲）。"
else
  echo "发现服务进程 PID: $(echo "$PIDS" | tr '\n' ' ')"
  echo "$PIDS" | xargs kill 2>/dev/null
  sleep 1
  # 复查，若仍存活则强制结束
  LEFT="$(lsof -nP -iTCP:5000 -sTCP:LISTEN -t 2>/dev/null)"
  if [ -n "$LEFT" ]; then
    echo "部分进程未退出，正在强制结束: $(echo "$LEFT" | tr '\n' ' ')"
    echo "$LEFT" | xargs kill -9 2>/dev/null
  fi
  echo "已停止。"
fi

echo ""
read -r -p "按回车关闭窗口..." _
