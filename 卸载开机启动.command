#!/bin/bash
# 双击卸载：服务器开机自启 + 交易日自动汇总（不删除数据与历史）
cd "$(dirname "$0")" || exit 1
PYTHON="/usr/local/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

echo "============================================================"
echo "  卸载开机自启 / 交易日自动汇总"
echo "============================================================"
"$PYTHON" scripts/setup_autostart.py uninstall
echo ""
read -r -p "按回车关闭窗口..." _
