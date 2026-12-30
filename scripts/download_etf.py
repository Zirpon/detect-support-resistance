#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载全部 ETF 的前复权历史日线，写成项目可直接读取的 {代码}_D1.parquet。

数据源：同花顺官方 REST /api/fund/market/historical-batch（每批最多 10 只，近 5 年）。
ETF 日线本身已是前复权口径，因此：
  - 输出命名用 {6位代码}_D1.parquet（大写 D1），走 local_data_loader 的通用路径，
    不会套 A 股复权因子；
  - time = date_ms / 1000（普通 unix 秒），通用路径会按上海时区解析成交易日。

用法：
    python scripts/download_etf.py                      # 下载全部 ETF
    python scripts/download_etf.py --limit 20           # 只下载前 20 只（验证用）
    python scripts/download_etf.py --years 3            # 指定回溯年数（≤5）
    python scripts/download_etf.py --refresh-names      # 同时刷新 ETF 名称映射

API Key 读取顺序：环境变量 HITHINK_FINANCE_API_KEY → 本地 .hithink_key.txt。
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from direct_http import direct_open  # noqa: E402

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://fuyao.aicubes.cn"
KEY_FILE = ROOT / ".hithink_key.txt"
NAMES_FILE = ROOT / "data" / "stock_names.json"
BATCH = 10
MAX_YEARS = 5


def _ssl_ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def get_api_key() -> str:
    key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if key:
        return key
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _get(path: str, params: dict, key: str, retries: int = 3) -> dict:
    import urllib.parse
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    ctx = _ssl_ctx()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"X-api-key": key})
            with direct_open(req, timeout=90, ctx=ctx) as r:
                payload = json.loads(r.read().decode("utf-8"))
            if payload.get("code") != 0:
                raise RuntimeError(f"业务错误 code={payload.get('code')} "
                                   f"msg={payload.get('message')}")
            return payload
        except Exception as e:
            last = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise last


def fetch_etf_codes(key: str, asset_type: str = "fund-etf") -> list:
    """拉取全部 ETF / LOF 的 thscode / ticker / name。"""
    items = []
    offset = 0
    while True:
        d = _get("/api/meta/tickers/list", {
            "asset_type": asset_type, "limit": 10000, "offset": offset,
        }, key)
        batch = (d.get("data") or {}).get("item", [])
        items.extend(batch)
        if len(batch) < 10000:
            break
        offset += 10000
    return items


def _to_project_df(records: list) -> pd.DataFrame:
    df = pd.DataFrame(records)
    if df.empty:
        return df
    out = pd.DataFrame({
        "time": df["date_ms"].to_numpy(np.float64) / 1000.0,
        "open": df["open_price"].to_numpy(np.float64),
        "high": df["high_price"].to_numpy(np.float64),
        "low": df["low_price"].to_numpy(np.float64),
        "close": df["close_price"].to_numpy(np.float64),
        "tick_volume": df["volume"].to_numpy(np.float64),
    })
    out = out.dropna(subset=["time", "open", "high", "low", "close", "tick_volume"])
    out = out[out["tick_volume"] > 0]
    ok = ((out["high"] >= out["low"]) & (out["high"] >= out["open"]) &
          (out["high"] >= out["close"]) & (out["low"] <= out["open"]) &
          (out["low"] <= out["close"]) & (out["low"] > 0))
    out = out[ok]
    out = out.drop_duplicates(subset=["time"], keep="last").sort_values("time")
    return out.reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=str(ROOT / "ths_data"), help="K线输出目录")
    ap.add_argument("--years", type=int, default=5, help="回溯年数（≤5）")
    ap.add_argument("--limit", type=int, default=0, help="只下载前 N 只（验证用）")
    ap.add_argument("--refresh-names", action="store_true", help="把 ETF 名称合并进 stock_names.json")
    ap.add_argument("--recent-days", type=int, default=0,
                    help=">0 时只拉最近 N 天并合并进已有文件（增量更新模式，不覆盖历史）")
    ap.add_argument("--asset-type", default="fund-etf", choices=["fund-etf", "fund-lof"],
                    help="标的类型：fund-etf（默认）或 fund-lof")
    args = ap.parse_args()

    key = get_api_key()
    if not key:
        print("缺少 API Key：设置环境变量或创建 .hithink_key.txt", file=sys.stderr)
        return 2

    end = int(time.time() * 1000)
    if args.recent_days > 0:
        start = end - args.recent_days * 24 * 3600 * 1000
    else:
        years = max(1, min(args.years, MAX_YEARS))
        start = end - years * 365 * 24 * 3600 * 1000

    print(f"[etf] 拉取 {args.asset_type} 代码表 …", file=sys.stderr)
    etfs = fetch_etf_codes(key, args.asset_type)
    if args.limit:
        etfs = etfs[:args.limit]
    window_desc = f"最近 {args.recent_days} 天（增量合并）" if args.recent_days > 0 else f"回溯 {years} 年"
    print(f"[etf] 共 {len(etfs)} 只 ETF，{window_desc}", file=sys.stderr)

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 名称表：始终记录本次拿到的 ETF 名称（默认合并，保证界面能显示）
    name_updates = {e["ticker"]: e["name"] for e in etfs if e.get("ticker") and e.get("name")}

    written = 0
    failed = []
    empty = []
    total_batches = (len(etfs) + BATCH - 1) // BATCH
    for bi in range(total_batches):
        chunk = etfs[bi * BATCH:(bi + 1) * BATCH]
        thscodes = [e["thscode"] for e in chunk if e.get("thscode")]
        if not thscodes:
            continue
        try:
            d = _get("/api/fund/market/historical-batch", {
                "thscodes": ",".join(thscodes), "interval": "1d",
                "start": start, "end": end,
            }, key)
        except Exception as e:
            failed.extend(thscodes)
            print(f"[etf] 批次 {bi+1}/{total_batches} 失败: {e}", file=sys.stderr)
            continue
        groups = (d.get("data") or {}).get("item", [])
        by_code = {g.get("thscode"): g.get("item", []) for g in groups}
        for e in chunk:
            thscode = e.get("thscode")
            ticker = e.get("ticker")
            records = by_code.get(thscode) or []
            if not records:
                empty.append(thscode)
                continue
            df = _to_project_df(records)
            if df.empty:
                empty.append(thscode)
                continue
            target = out_dir / f"{ticker}_D1.parquet"
            if args.recent_days > 0 and target.exists():
                # 增量模式：与已有历史按 time 合并去重，不覆盖
                try:
                    old = pd.read_parquet(target)
                    merged = pd.concat([old, df], ignore_index=True)
                    merged = merged.drop_duplicates(subset=["time"], keep="last")
                    merged = merged.sort_values("time").reset_index(drop=True)
                    df = merged
                except Exception:
                    pass  # 读取失败则用新数据覆盖
            df.to_parquet(target, index=False)
            written += 1
        if (bi + 1) % 10 == 0 or bi + 1 == total_batches:
            print(f"[etf] 批次 {bi+1}/{total_batches}，已写 {written} 只", file=sys.stderr)

    # 合并名称表（全量模式默认写；增量模式仅在显式 --refresh-names 时写）
    if args.refresh_names or args.recent_days <= 0:
        try:
            names = {}
            if NAMES_FILE.exists():
                names = json.loads(NAMES_FILE.read_text(encoding="utf-8"))
            names.update(name_updates)
            NAMES_FILE.write_text(
                json.dumps(names, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8")
            print(f"[etf] 名称表已更新: {NAMES_FILE}（共 {len(names)} 条）", file=sys.stderr)
        except Exception as e:
            print(f"[etf] 名称表写入失败: {e}", file=sys.stderr)

    print(json.dumps({
        "etf_total": len(etfs), "written": written,
        "failed": len(failed), "empty": len(empty),
        "out_dir": str(out_dir),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
