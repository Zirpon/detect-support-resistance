#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务守护：确保 Web 服务常驻运行。

为什么需要它：
  launchd（开机自启）在部分受限环境里 bootstrap 会失败（I/O error），
  而普通的 nohup/disown 启动的子进程会随父会话一起被回收。
  本脚本用「双层 fork + setsid」把服务进程完全脱离当前会话与进程组，
  这样无论从哪个终端、哪个 Agent 会话启动，服务都能长期存活。

用法：
  python scripts/keepalive.py start    # 启动服务（若已在运行则跳过）
  python scripts/keepalive.py status   # 查看状态
  python scripts/keepalive.py stop     # 停止服务
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PID_FILE = ROOT / "logs" / "server.pid"
LOG_FILE = ROOT / "logs" / "server.out.log"
HEALTH_URL = "http://127.0.0.1:5000/api/health"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def running_pid() -> int | None:
    """从 pid 文件或端口探测服务进程。"""
    try:
        pid = int(PID_FILE.read_text().strip())
        if _alive(pid):
            return pid
    except (OSError, ValueError):
        pass
    # 回退：按端口找监听进程
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP:5000", "-sTCP:LISTEN", "-t"],
                             capture_output=True, text=True, timeout=6).stdout.strip()
        for tok in out.split():
            if tok.isdigit():
                return int(tok)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def healthy() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


def _spawn_detached() -> int:
    """双层 fork + setsid：彻底脱离当前会话/进程组/终端。

    第一层子进程 setsid 后再 fork，父进程立刻退出并被 init 接管，
    服务进程因此不会收到会话退出时的 SIGHUP，也不在原进程组里。
    """
    python = sys.executable
    env = os.environ.copy()
    # 剥离沙箱注入的 PYTHONPATH，避免长期进程依赖临时 shim
    pp = env.get("PYTHONPATH", "")
    if pp:
        kept = [x for x in pp.split(os.pathsep) if "sandbox-center-runtime-kit" not in x]
        env["PYTHONPATH"] = os.pathsep.join(kept)
    env["SR_NO_RELOAD"] = "1"   # 单进程运行，避免 Flask reloader 分叉

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG_FILE, "a", encoding="utf-8")

    # setsid + 双 fork：让服务彻底脱离当前会话与进程组
    def _preexec():
        os.setsid()
        if os.fork() > 0:
            os._exit(0)

    p = subprocess.Popen(
        [python, str(ROOT / "app.py")],
        cwd=str(ROOT), env=env,
        stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        preexec_fn=_preexec,
        start_new_session=False,
    )
    return p.pid


def start() -> int:
    pid = running_pid()
    if pid and healthy():
        print(f"[keepalive] 服务已在运行 pid={pid}")
        return 0
    if pid:
        print(f"[keepalive] 发现残留进程 pid={pid}，先终止")
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(1.2)
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    pid = _spawn_detached()
    # 等服务起来
    for _ in range(40):
        time.sleep(0.5)
        if healthy():
            real = running_pid() or pid
            try:
                PID_FILE.write_text(str(real), encoding="utf-8")
            except OSError:
                pass
            print(f"[keepalive] 服务已启动 pid={real} → http://127.0.0.1:5000")
            return 0
    print("[keepalive] 启动超时，请查看 logs/server.err.log", file=sys.stderr)
    return 1


def stop() -> int:
    pid = running_pid()
    if not pid:
        print("[keepalive] 服务未在运行")
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(1.2)
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)
    except OSError as e:
        print(f"[keepalive] 停止失败: {e}", file=sys.stderr)
        return 1
    try:
        PID_FILE.unlink()
    except OSError:
        pass
    print("[keepalive] 服务已停止")
    return 0


def status() -> int:
    pid = running_pid()
    ok = healthy()
    print(json.dumps({
        "running": bool(pid), "pid": pid, "healthy": ok,
        "pid_file": str(PID_FILE),
    }, ensure_ascii=False))
    return 0 if ok else 1


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "start":
        return start()
    if action == "stop":
        return stop()
    if action == "status":
        return status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
