#!/bin/bash
# ==============================================================
#  一键修复开机自启与每日定时任务
#  适用场景：launchd 因会话权限问题未能接管标签
#  用法：双击本文件（在正常桌面登录状态下）
# ==============================================================
cd "$(dirname "$0")" || exit 1

PYTHON="/usr/local/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

echo "============================================================"
echo "  修复开机自启 + 每日 16:00 自动汇总"
echo "  目录: $(pwd)"
echo "============================================================"
echo ""

if [ -z "$PYTHON" ]; then
  echo "[错误] 未找到 Python 3"
  read -r -p "按回车关闭窗口..." _
  exit 1
fi

# 1) 停掉可能残留的旧服务
echo "[1/4] 停止旧服务进程 ..."
"$PYTHON" scripts/keepalive.py stop 2>/dev/null
PIDS="$(lsof -nP -iTCP:5000 -sTCP:LISTEN -t 2>/dev/null)"
if [ -n "$PIDS" ]; then
  echo "$PIDS" | xargs kill 2>/dev/null
  sleep 1
fi

# 2) 重装 launchd 配置
echo "[2/4] 重新安装 launchd 配置 ..."
"$PYTHON" scripts/setup_autostart.py install
echo ""

# 3) 验证是否真的被 launchd 接管
echo "[3/4] 验证 launchd 加载状态 ..."
"$PYTHON" scripts/setup_autostart.py status
echo ""

# 4) 启动服务
echo "[4/4] 启动服务 ..."
"$PYTHON" scripts/keepalive.py start
echo ""

echo "============================================================"
echo "  完成。请在浏览器打开 http://127.0.0.1:5000 验证。"
echo "============================================================"
read -r -p "按回车关闭窗口..." _
