#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把同花顺官方 10 日增量日 K 合并进本地 ths_data（不覆盖历史）。

供 Web「获取最新数据」按钮调用，也可命令行运行：

    python scripts/update_latest.py

API Key 读取顺序：环境变量 HITHINK_FINANCE_API_KEY → 本地 .hithink_key.txt。
本地 key 文件不进 Git（见 .gitignore）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from download_hithink_dump import BASE_URL, ENDPOINTS  # noqa: E402
from direct_http import direct_open  # noqa: E402

KEY_FILE = ROOT / ".hithink_key.txt"
INC_TMP = Path("/tmp/a_share_daily_k_10d.parquet")
STOCK_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")
DUMP_COLS = ["thscode", "date_ms", "open_price", "high_price", "low_price",
             "close_price", "volume"]


def get_api_key() -> str:
    key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if key:
        return key
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _progress(stage: str, pct: int, msg: str = ""):
    print(json.dumps({"stage": stage, "pct": pct, "msg": msg}, ensure_ascii=False),
          flush=True)


def _ssl_ctx():
    """用 certifi 的 CA，避免部分 Python 环境找不到系统证书导致 CERTIFICATE_VERIFY_FAILED。"""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def download_incremental(key: str, out_path: Path):
    import urllib.request
    ctx = _ssl_ctx()
    url = BASE_URL + ENDPOINTS["daily-k-10d"]
    req = urllib.request.Request(url, headers={"X-api-key": key}, method="GET")
    with direct_open(req, timeout=60, ctx=ctx) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"签名失败: {payload.get('message')}")
    signed = (payload.get("data") or {}).get("presigned_url")
    if not signed:
        raise RuntimeError("响应缺少 presigned_url")
    tmp = str(out_path) + ".part"
    with direct_open(signed, timeout=900, ctx=ctx) as resp, open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    os.replace(tmp, out_path)


def _to_project_time(date_ms: np.ndarray) -> np.ndarray:
    """与 convert_hithink_dump.py 一致：北京时间零点补 8h，time=unix秒。"""
    return (date_ms.astype(np.float64) + 8 * 3600 * 1000) / 1_000_000.0


def merge_incremental(inc_path: Path, data_dir: Path) -> dict:
    inc = pd.read_parquet(inc_path)
    missing = [c for c in DUMP_COLS if c not in inc.columns]
    if missing:
        raise ValueError(f"增量 dump 缺少列: {missing}")

    # 按代码分组，预先算好项目格式的新行
    new_by_code: dict[str, pd.DataFrame] = {}
    for thscode, g in inc.groupby("thscode", sort=False):
        m = STOCK_CODE_RE.match(str(thscode))
        if not m:
            continue
        code = m.group(1)
        out = pd.DataFrame({
            "time": _to_project_time(g["date_ms"].to_numpy()),
            "open": g["open_price"].to_numpy(np.float64),
            "high": g["high_price"].to_numpy(np.float64),
            "low": g["low_price"].to_numpy(np.float64),
            "close": g["close_price"].to_numpy(np.float64),
            "tick_volume": g["volume"].to_numpy(np.float64) / 100.0,  # 股 → 手
        })
        out = out.dropna(subset=["time", "open", "high", "low", "close", "tick_volume"])
        out = out[out["tick_volume"] > 0]
        out = out.drop_duplicates(subset=["time"], keep="last").sort_values("time")
        if not out.empty:
            new_by_code[code] = out

    total_codes = len(new_by_code)
    updated = 0
    added_rows = 0
    skipped = 0
    for i, (code, new) in enumerate(new_by_code.items(), 1):
        path = data_dir / f"{code}_daily.parquet"
        try:
            if path.exists():
                old = pd.read_parquet(path)
                merged = pd.concat([old, new], ignore_index=True)
                merged = merged.drop_duplicates(subset=["time"], keep="last")
                merged = merged.sort_values("time").reset_index(drop=True)
                delta = len(merged) - len(old)
            else:
                # 新上市标的：本地无文件则直接建立
                merged = new.reset_index(drop=True)
                delta = len(merged)
            merged.to_parquet(path, index=False)
            updated += 1
            added_rows += delta
        except Exception:
            skipped += 1
        if i % 500 == 0 or i == total_codes:
            _progress("merge", 50 + int(45 * i / max(1, total_codes)),
                      f"合并 {i}/{total_codes} 只")

    return {
        "codes_in_increment": total_codes,
        "files_updated": updated,
        "rows_added": int(added_rows),
        "files_failed": skipped,
        "data_dir": str(data_dir),
    }


def run_update(data_dir: str) -> dict:
    key = get_api_key()
    if not key:
        raise RuntimeError("缺少 API Key：请设置环境变量 HITHINK_FINANCE_API_KEY，"
                           "或在项目根目录创建 .hithink_key.txt")
    ddir = Path(data_dir).expanduser().resolve()
    if not ddir.is_dir():
        raise RuntimeError(f"数据文件夹不存在: {ddir}")

    _progress("download", 5, "正在下载近 10 交易日增量数据…")
    download_incremental(key, INC_TMP)
    _progress("download", 15, "A股增量下载完成，正在合并…")
    stats = merge_incremental(INC_TMP, ddir)
    stats["kind"] = "a-share"

    # ETF 增量：拉最近 10 天并按 time 合并进已有 ETF 文件（不覆盖历史）
    try:
        _progress("etf", 93, "正在更新 ETF 最新数据…")
        import subprocess
        etf_script = str(Path(__file__).resolve().parent / "download_etf.py")
        env = os.environ.copy()
        env["HITHINK_FINANCE_API_KEY"] = key
        proc = subprocess.run(
            [sys.executable, etf_script, "--recent-days", "10", "--out-dir", str(ddir)],
            capture_output=True, text=True, timeout=900, env=env,
        )
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                    stats["etf_written"] = ev.get("written")
                    stats["etf_empty"] = ev.get("empty")
                except ValueError:
                    pass
    except Exception as e:
        stats["etf_error"] = str(e)[:200]

    _progress("done", 100, "更新完成")
    return stats


def main() -> int:
    data_dir = os.environ.get("SR_DATA_DIR", "")
    if not data_dir:
        state_file = ROOT / ".data_dir.txt"
        if state_file.exists():
            data_dir = state_file.read_text(encoding="utf-8").strip()
    if not data_dir:
        print("请设置 SR_DATA_DIR 或 .data_dir.txt", file=sys.stderr)
        return 2
    try:
        stats = run_update(data_dir)
    except Exception as exc:
        print(f"更新失败: {exc}", file=sys.stderr)
        return 1
    print("更新结果:", json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
