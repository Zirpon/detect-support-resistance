#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立的服务器控制脚本：stop / restart。

由 Web 接口以独立进程调用，避免"服务杀掉自己导致重启逻辑中断"的问题。
用法：python scripts/server_ctl.py stop|restart
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LABEL = "com.densitysr.server"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _cmd(args: list[str]) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=6).stdout.strip()
    except Exception:
        return ""


def server_pids() -> set[int]:
    pids: set[int] = set()
    out = _cmd(["lsof", "-nP", "-iTCP:5000", "-sTCP:LISTEN", "-t"])
    for token in out.split():
        if token.isdigit():
            pids.add(int(token))
    # debug 模式的父 reloader：子进程的父进程如果命令行含 app.py，一并处理
    for pid in list(pids):
        ppid = _cmd(["ps", "-p", str(pid), "-o", "ppid="])
        if ppid.isdigit():
            parent_cmd = _cmd(["ps", "-p", ppid, "-o", "command="])
            if "app.py" in parent_cmd:
                pids.add(int(ppid))
    return pids


def _label_loaded() -> bool:
    """launchd 是否真的接管了该标签。

    注意：`launchctl load -w` 在部分受限环境下会返回 0 但并未真正托管，
    只有 `launchctl list` / `launchctl print` 能查到才算数。
    """
    out = _cmd(["launchctl", "list"])
    if "com.densitysr.server" in out:
        return True
    uid = os.getuid()
    r = _cmd(["launchctl", "print", f"gui/{uid}/com.densitysr.server"])
    return "com.densitysr.server" in r


def launchctl(action: str) -> bool:
    """action: bootout(卸载) / bootstrap(加载)。返回是否成功。"""
    if not PLIST.exists():
        return False
    uid = os.getuid()
    r = subprocess.run(["launchctl", action, f"gui/{uid}", str(PLIST)],
                       capture_output=True, text=True)
    if r.returncode == 0:
        return True
    # 兼容旧系统语法
    alt = "unload" if action == "bootout" else "load"
    r = subprocess.run(["launchctl", alt, "-w", str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        return False
    # 旧语法可能"成功"但实际未托管，必须再验证一次
    return _label_loaded()


def kill_server():
    launchctl("bootout")   # 先让 launchd 停止托管，避免 KeepAlive 干扰
    pids = server_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(1.2)
    for pid in pids:
        try:
            os.kill(pid, 0)
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def start_server():
    if launchctl("bootstrap"):
        return
    # 未安装开机启动或 launchctl 失败：直接后台拉起
    logs = ROOT / "logs"
    out = None
    try:
        if not logs.exists():
            logs.mkdir(parents=True, exist_ok=True)
        out = open(logs / "server.out.log", "a", encoding="utf-8")
    except Exception:
        out = None  # 受限环境写不了日志也不阻塞启动
    # 交给 keepalive 启动：双层 fork + setsid，服务彻底脱离当前会话，
    # 网页上的「重启服务」按钮退出后服务依然存活。
    keepalive = ROOT / "scripts" / "keepalive.py"
    if keepalive.exists():
        # 必须完全脱离当前进程组启动：server_ctl 自身退出时，
        # 若 keepalive 还在同一进程组里会被一起回收。
        try:
            klog = open(ROOT / "logs" / "server_ctl.log", "a", encoding="utf-8")
            subprocess.Popen(
                [sys.executable, str(keepalive), "start"],
                cwd=str(ROOT), stdout=klog, stderr=klog,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
            return
        except OSError as e:
            print(f"  [提示] keepalive 调用异常: {e}")

    python = sys.executable
    env = os.environ.copy()
    # 不把当前会话的沙箱 shim 注入长期运行的服务进程
    pp = env.get("PYTHONPATH", "")
    if pp:
        kept = [p for p in pp.split(os.pathsep) if "sandbox-center-runtime-kit" not in p]
        env["PYTHONPATH"] = os.pathsep.join(kept)
    env["SR_NO_RELOAD"] = "1"   # 单进程启动，避免 reloader 分叉
    kwargs = dict(cwd=str(ROOT), env=env, start_new_session=True)
    if out is not None:
        kwargs.update(stdout=out, stderr=subprocess.STDOUT)
    subprocess.Popen([python, str(ROOT / "app.py")], **kwargs)


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    time.sleep(1.0)  # 等 HTTP 响应发出去
    if action == "stop":
        kill_server()
    elif action == "restart":
        kill_server()
        time.sleep(0.8)
        start_server()
    else:
        print("用法: server_ctl.py stop|restart", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
