#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装/卸载 macOS 开机自启与每日收盘自动汇总（launchd）。

    python scripts/setup_autostart.py install     # 安装
    python scripts/setup_autostart.py uninstall   # 卸载
    python scripts/setup_autostart.py status      # 查看状态

也可以直接双击项目根目录的「安装开机启动.command」「卸载开机启动.command」。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS = Path.home() / "Library" / "LaunchAgents"
SERVER_LABEL = "com.densitysr.server"
DAILY_LABEL = "com.densitysr.daily"
SERVER_PLIST = AGENTS / f"{SERVER_LABEL}.plist"
DAILY_PLIST = AGENTS / f"{DAILY_LABEL}.plist"
PYTHON = sys.executable or "/usr/local/bin/python3"


def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _plist(label: str, program: list[str], extra: str) -> str:
    args = "\n".join(f"    <string>{_xml_escape(a)}</string>" for a in program)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key>
  <array>
{args}
  </array>
  <key>WorkingDirectory</key><string>{_xml_escape(str(ROOT))}</string>
{extra}
</dict>
</plist>
"""


def _label_loaded(label: str) -> bool:
    """标签是否真的被 launchd 接管。

    注意：`launchctl load -w` 在部分受限环境下会返回 0 但并未真正托管，
    必须用 print/list 实际查询到才算数。
    """
    uid = os.getuid()
    r = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"],
                       capture_output=True, text=True)
    if r.returncode == 0 and label in r.stdout:
        return True
    try:
        out = subprocess.check_output(["launchctl", "list"], text=True, timeout=6)
        return label in out
    except Exception:
        return False


def _launchctl(action: str, plist: Path, label: str = "") -> bool:
    uid = os.getuid()
    r = subprocess.run(["launchctl", action, f"gui/{uid}", str(plist)],
                       capture_output=True, text=True)
    ok = r.returncode == 0
    if not ok:
        alt = "unload" if action == "bootout" else "load"
        r2 = subprocess.run(["launchctl", alt, "-w", str(plist)],
                            capture_output=True, text=True)
        ok = r2.returncode == 0
        err = (r.stderr or r2.stderr).strip()
    else:
        err = r.stderr.strip()
    if action == "bootstrap" and ok and label:
        # 必须确认真的被接管（受限环境下 load 可能"成功"但实际未加载）
        time.sleep(0.4)
        if not _label_loaded(label):
            print(f"  [警告] {label} 未真正被 launchd 接管"
                  f"（launchctl 返回 0 但查询不到）")
            if err:
                print(f"         launchctl 输出: {err[:160]}")
            return False
    if not ok:
        print(f"  [提示] launchctl {action} 未成功: {err[:160]}")
    return ok


def install() -> int:
    try:
        AGENTS.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        pass
    try:
        (ROOT / "logs").mkdir(exist_ok=True)
    except FileExistsError:
        pass
    log = lambda name: str(ROOT / "logs" / name)

    server_xml = _plist(
        SERVER_LABEL,
        [PYTHON, str(ROOT / "app.py")],
        f"""  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><false/>
  <key>EnvironmentVariables</key>
  <dict><key>SR_NO_RELOAD</key><string>1</string></dict>
  <key>StandardOutPath</key><string>{_xml_escape(log('server.out.log'))}</string>
  <key>StandardErrorPath</key><string>{_xml_escape(log('server.err.log'))}</string>""",
    )
    # mon~fri 16:00 本地时间（北京时区）自动更新+汇总+通知
    weekdays = "\n".join(
        f"""    <dict>
      <key>Weekday</key><integer>{d}</integer>
      <key>Hour</key><integer>16</integer>
      <key>Minute</key><integer>0</integer>
    </dict>""" for d in range(1, 6)
    )
    daily_xml = _plist(
        DAILY_LABEL,
        [PYTHON, str(ROOT / "scripts" / "daily_job.py"), "--auto"],
        f"""  <key>StartCalendarInterval</key>
  <array>
{weekdays}
  </array>
  <key>StandardOutPath</key><string>{_xml_escape(log('daily.out.log'))}</string>
  <key>StandardErrorPath</key><string>{_xml_escape(log('daily.err.log'))}</string>""",
    )

    results = []
    for plist, xml, label in ((SERVER_PLIST, server_xml, SERVER_LABEL),
                              (DAILY_PLIST, daily_xml, DAILY_LABEL)):
        _launchctl("bootout", plist, label)
        plist.write_text(xml, encoding="utf-8")
        print(f"  已写入 {plist}")
        ok = _launchctl("bootstrap", plist, label)
        results.append((label, ok))
        print(f"  {'✓' if ok else '✗'} {label} {'已加载' if ok else '加载失败'}")

    print("\n安装完成：")
    print("  · 服务器：登录时自动启动（端口 5000）")
    print("  · 自动汇总：周一至周五 16:00（本地时间）")
    print("  · 日志目录：", ROOT / "logs")
    print("  · 通知配置：复制 notify_config.example.json 为 notify_config.json 并填入 webhook")
    failed = [lb for lb, ok in results if not ok]
    if failed:
        print("\n⚠ 以下标签未能被 launchd 接管：", ", ".join(failed))
        print("  常见原因：当前会话缺少 launchd 权限（受限/无人值守会话）。")
        print("  处理办法（任选其一）：")
        print("   1) 退出当前受限会话，在正常桌面登录后重新双击「安装开机启动.command」")
        print("   2) 服务内置调度器已就绪：只要 Web 服务在运行，")
        print("      工作日 16:05 会自动执行「更新 + 全品种汇总 + 飞书通知」，")
        print("      开机自启只需保证服务被拉起即可。")
    return 0


def uninstall() -> int:
    for plist, label in ((SERVER_PLIST, SERVER_LABEL), (DAILY_PLIST, DAILY_LABEL)):
        if plist.exists():
            _launchctl("bootout", plist)
            plist.unlink()
            print(f"  已卸载 {label}")
    print("已卸载开机自启与自动汇总（数据与历史记录保留）。")
    return 0


def status() -> int:
    for label in (SERVER_LABEL, DAILY_LABEL):
        print(f"  {label}: {'已加载' if _label_loaded(label) else '未加载'}")
    print(f"  服务器 plist: {'存在' if SERVER_PLIST.exists() else '未安装'}")
    print(f"  自动汇总 plist: {'存在' if DAILY_PLIST.exists() else '未安装'}")
    # 服务内置调度器状态
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:5000/api/daily_job/scheduler",
                                    timeout=3) as r:
            import json as _json
            d = _json.loads(r.read().decode("utf-8"))
        print(f"  服务内置调度器: {'已启用' if d.get('enabled') else '未启用'}"
              f"（{d.get('schedule','')}）")
        ls = d.get("last_status") or {}
        if ls.get("date"):
            print(f"  上次执行: {ls.get('date')} {ls.get('ts','')}")
    except Exception:
        print("  服务内置调度器: 服务未运行（无法查询）")
    return 0


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "install":
        raise SystemExit(install())
    if action == "uninstall":
        raise SystemExit(uninstall())
    raise SystemExit(status())
