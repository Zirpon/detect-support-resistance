#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载全市场 LOF 日线（新浪财经公开行情），写成 {代码}_D1.parquet。

同花顺官方 /api/fund/market/historical-batch 对 fund-lof 返回
code=3004 Capability not supported for target type，因此 LOF 用新浪日线源。
LOF 无复权因子，直接写 {code}_D1.parquet（走通用路径，不套 A 股复权）。
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.download_etf import _get, get_api_key
from src.live_kline import _fetch_sina

NAMES_FILE = ROOT / "data" / "stock_names.json"
OUT_DIR = ROOT / "ths_data"


def fetch_lof_codes(key: str) -> list:
    items = []
    offset = 0
    while True:
        d = _get("/api/meta/tickers/list", {
            "asset_type": "fund-lof", "limit": 10000, "offset": offset,
        }, key)
        batch = (d.get("data") or {}).get("item", [])
        items.extend(batch)
        if len(batch) < 10000:
            break
        offset += 10000
    return items


def main() -> int:
    key = get_api_key()
    if not key:
        print("缺少 API Key", file=sys.stderr)
        return 2
    items = fetch_lof_codes(key)
    print(f"[lof] 共 {len(items)} 只 LOF", file=sys.stderr)
    names = {}
    try:
        names = json.loads(NAMES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    for e in items:
        if e.get("ticker") and e.get("name"):
            names[e["ticker"]] = e["name"]
    NAMES_FILE.write_text(json.dumps(names, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = fail = 0
    def _one(e):
        code = str(e.get("ticker") or "").strip()
        if len(code) != 6 or not code.isdigit():
            return False
        try:
            df = _fetch_sina(code, 240, 800)
        except Exception:
            return False
        if df.empty or len(df) < 30:
            return False
        out = pd.DataFrame({
            "time": (df["date"].astype("int64") // 10 ** 9).astype("float64"),
            "open": df["open"].to_numpy(float),
            "high": df["high"].to_numpy(float),
            "low": df["low"].to_numpy(float),
            "close": df["close"].to_numpy(float),
            "tick_volume": df["volume"].to_numpy(float),
        })
        out.to_parquet(OUT_DIR / f"{code}_D1.parquet", index=False)
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        for r in ex.map(_one, items):
            if r:
                ok += 1
            else:
                fail += 1
    print(f"[lof] 完成：成功 {ok}，失败/无数据 {fail}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
