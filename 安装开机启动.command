#!/bin/bash
# 双击安装：服务器开机自启 + 交易日 16:00 自动更新汇总并通知
cd "$(dirname "$0")" || exit 1
PYTHON="/usr/local/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

echo "============================================================"
echo "  安装开机自启 / 交易日自动汇总"
echo "============================================================"

if [ -z "$PYTHON" ]; then
  echo "[错误] 未找到 Python 3"; read -r -p "按回车关闭..." _; exit 1
fi

"$PYTHON" scripts/setup_autostart.py install

echo ""
echo "提示：若想收到汇总通知，先复制 notify_config.example.json 为 notify_config.json"
echo "      并填入飞书/钉钉等机器人的 webhook。"
echo ""
read -r -p "按回车关闭窗口..." _
