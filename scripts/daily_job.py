#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交易日收市后：增量更新 → 全品种汇总 → 落盘历史 → 发送通知。

由 launchd 每周一到周五 16:00 自动调用；也可手动运行：
    python scripts/daily_job.py

状态写入 data/daily_job_status.json，网页概览面板读取展示。
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import config  # noqa: E402
from app import compute_analyze_all, get_data_dir  # noqa: E402
from update_latest import run_update  # noqa: E402
import notify  # noqa: E402

STATUS_FILE = ROOT / "data" / "daily_job_status.json"
LOCK_FILE = ROOT / "data" / ".daily_job.lock"
TOP_N = 8


def _acquire_lock():
    """跨进程独占锁：launchd 与内置调度器可能同时触发，只允许一个跑。"""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = open(LOCK_FILE, "w", encoding="utf-8")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        return None
    fd.write(f"pid={os.getpid()} ts={datetime.now():%Y-%m-%d %H:%M:%S}\n")
    fd.flush()
    return fd


def _resolve_data_dir() -> str:
    d = os.environ.get("SR_DATA_DIR", "").strip()
    if not d:
        d = get_data_dir()
    if not d:
        state = ROOT / ".data_dir.txt"
        if state.exists():
            d = state.read_text(encoding="utf-8").strip()
    return d


def _fmt_price(v) -> str:
    if v is None:
        return "—"
    a = abs(float(v))
    d = 2 if a >= 10 else (4 if a >= 1 else 5)
    return f"{float(v):,.{d}f}"


def _build_message(stats: dict, payload: dict, update_error: str | None) -> tuple[str, str]:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    s = payload["summary"]
    rows = payload["rows"]
    title = f"DENSITY·SR 收盘汇总 · {now}"

    lines = [f"【每日收盘自动汇总】{now}", ""]

    if update_error:
        lines += [f"■ 数据更新：失败（{update_error[:120]}）", "  仍基于本地已有数据完成汇总。"]
    elif stats:
        a = stats.get("rows_added", 0)
        etf = stats.get("etf_written")
        etf_txt = f"；ETF 更新 {etf} 只" if etf is not None else ""
        lines.append(f"■ 数据更新：A股 {stats.get('files_updated', 0)} 只，新增 K 线 {a} 条{etf_txt}")

    lines += [
        f"■ 全品种扫描：成功 {s.get('analyzed', 0)}/{s.get('total', 0)}"
        + (f"，失败 {s['failed']}" if s.get("failed") else ""),
        f"■ 全市场资金流：{s.get('moneyflow_count', 0)} 只（主力净流入/净占比/四档单）",
        f"■ 预排序快照：SQLite 已落盘，11 字段 × 升降序，网页打开即刻分页",
        f"■ 趋势分布：上涨 {s.get('n_up', 0)} / 下跌 {s.get('n_down', 0)}"
        f" / 其余 {max(0, s.get('analyzed', 0) - s.get('n_up', 0) - s.get('n_down', 0))}",
        f"■ 当前排序：{s.get('sort_label', '做多适宜度')}（{s.get('sort_basis', '')}）",
        "",
        f"■ 做多优先 TOP {min(TOP_N, len(rows))}",
    ]
    for i, r in enumerate(rows[:TOP_N], 1):
        chg = r.get("change_pct")
        chg_txt = f"{chg:+.2f}%" if chg is not None else "—"
        lines.append(
            f"{i}. {r['symbol']} {r.get('name') or ''}  {_fmt_price(r.get('current_price'))}  "
            f"{chg_txt}  {r.get('trend_label') or '—'}  适宜度 {r.get('long_score')}"
        )
    lines += ["", "完整结果可在网页「全盘扫描历史」中按日期回看（永久留存每次快照）。"]
    return title, "\n".join(lines)


def _write_status(status: dict):
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATUS_FILE)


def run(trigger: str = "auto") -> dict:
    now = datetime.now()
    status = {
        "ok": False,
        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "trigger": trigger,
        "message": "",
    }
    update_stats = None
    update_error = None
    data_dir = _resolve_data_dir()
    status["data_dir"] = data_dir

    try:
        if not data_dir or not Path(data_dir).is_dir():
            raise RuntimeError(f"数据文件夹无效: {data_dir or '(未设置)'}")
        print(f"[1/3] 更新最新数据: {data_dir}", flush=True)
        update_stats = run_update(data_dir)
        status["update"] = update_stats
    except Exception as e:
        update_error = str(e)
        status["update_error"] = update_error[:300]
        print(f"[警告] 数据更新失败: {e}", file=sys.stderr, flush=True)

    try:
        print("[2/3] 全品种汇总（含带外参考位 + 全市场资金流 + 预排序快照）…", flush=True)
        def _progress(stage, idx, total, symbol, nm, sector, msg):
            if idx and total and idx % 500 == 0 or stage == "moneyflow" and idx % 10 == 0:
                label = "扫描关键位" if stage == "scan" else "全市场资金流"
                print(f"  [{label}] {idx}/{total} {msg}", flush=True)
        payload = compute_analyze_all(
            data_dir, tf="D1",
            window=config.DEFAULT_WINDOW, n_zones=config.DEFAULT_N_ZONES,
            direction="long", sort_by="long", desc=True, save=False,
            write_snapshot=True, enrich_moneyflow=True, progress_cb=_progress,
            source="auto",
        )
        status.update({
            "snap_id": payload["summary"].get("snap_id"),
            "ok": True,
            "analyzed": payload["summary"].get("analyzed"),
            "total": payload["summary"].get("total"),
            "n_up": payload["summary"].get("n_up"),
            "n_down": payload["summary"].get("n_down"),
            "moneyflow_count": payload["summary"].get("moneyflow_count", 0),
            "top": [
                {
                    "symbol": r["symbol"], "name": r.get("name"),
                    "price": r.get("current_price"), "change_pct": r.get("change_pct"),
                    "trend": r.get("trend_label"), "score": r.get("long_score"),
                }
                for r in payload["rows"][:TOP_N]
            ],
        })
    except Exception as e:
        status["message"] = f"全品种汇总失败: {e}"
        status["traceback"] = traceback.format_exc()[-1500:]
        _write_status(status)
        print(status["message"], file=sys.stderr, flush=True)
        return status

    print("[3/3] 发送通知…", flush=True)
    title, text = _build_message(update_stats, payload, update_error)
    try:
        result = notify.send(title, text)
        status["notify"] = result
    except Exception as e:
        status["notify"] = f"通知失败: {e}"
    status["message"] = (f"完成：扫描 {status['analyzed']}/{status['total']}，"
                         f"上涨 {status['n_up']} 只 · {status.get('notify', '')}")
    _write_status(status)
    print(status["message"], flush=True)
    return status


def main() -> int:
    trigger = "manual"
    if "--auto" in sys.argv:
        trigger = "auto"
    lock = _acquire_lock()
    if lock is None:
        print(f"[{datetime.now():%H:%M:%S}] 每日任务已在运行中，跳过重复触发", flush=True)
        return 0
    try:
        s = run(trigger)
    finally:
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()
    return 0 if s.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
