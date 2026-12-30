#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把同花顺 Market Dumps 的 Parquet 转成 proj 可直接读取的 K 线 parquet 目录。

项目读取约定（见 src/local_data_loader.py 和 src/srlab/data.py）：
  - 个股：{6位代码}_daily.parquet，列 time/open/high/low/close/tick_volume
      * time = unix秒 / 1000（项目会再乘 1000 当 unix 秒用）
      * tick_volume 单位是“手”，官方 dump 的 volume 是“股”，这里除以 100
  - 指数/非个股：{symbol}_D1.parquet，time 用普通 unix 秒，volume 不换算

用法示例：
  python scripts/convert_hithink_dump.py \\
      --dump /tmp/a_share_daily_k_full.parquet \\
      --dump /tmp/a_share_daily_k_10d.parquet \\
      --out-dir /tmp/ths_parquet

  # 同时用官方复权事件生成项目因子缓存
  python scripts/convert_hithink_dump.py \\
      --dump /tmp/a_share_daily_k_full.parquet \\
      --factors /tmp/adj_factors_events.parquet \\
      --factor-out data/adj_factors_hithink.parquet \\
      --out-dir /tmp/ths_parquet

  # 把上证指数等 thscode 作为“指数/通用品种”输出（不按个股复权）
  python scripts/convert_hithink_dump.py \\
      --dump /tmp/a_share_daily_k_full.parquet \\
      --index-codes 000001.SH,399001.SZ \\
      --out-dir /tmp/ths_parquet
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional

import numpy as np
import pandas as pd

DUMP_COLS = [
    "thscode", "date_ms", "open_price", "high_price", "low_price",
    "close_price", "volume", "turnover",
]
FACTOR_COLS = [
    "thscode", "ex_date_ms", "dividend_per_share", "per_share_bonus",
    "allotment_ratio", "allotment_price",
]
STOCK_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")


def _read_parquet(path: str, required: List[str], label: str) -> pd.DataFrame:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{label}文件不存在: {path}")
    df = pd.read_parquet(path)
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"{label} {path} 缺少列: {missing}")
    return df


def load_dumps(paths: Iterable[str]) -> pd.DataFrame:
    frames = []
    for p in paths:
        frames.append(_read_parquet(p, DUMP_COLS, "日K dump"))
    df = pd.concat(frames, ignore_index=True)
    for col in DUMP_COLS[1:]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["thscode", "date_ms"])
    df = df[df["thscode"].astype(str).str.len() > 0].copy()
    # 增量 dump 与主 dump 可能有重叠窗口，按 (thscode, date_ms) 保留最后一份
    before = len(df)
    df = df.drop_duplicates(subset=["thscode", "date_ms"], keep="last")
    print(f"[dump] 读入 {before:,} 行，去重后 {len(df):,} 行，"
          f"{df['thscode'].nunique():,} 个 thscode")
    return df


def _beijing_date(ms: pd.Series) -> pd.Series:
    return (pd.to_datetime(ms, unit="ms", utc=True)
              .dt.tz_convert("Asia/Shanghai")
              .dt.tz_localize(None)
              .dt.normalize())


def _clean_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    df = df.dropna(subset=["open", "high", "low", "close", "tick_volume"])
    df = df[df["tick_volume"] > 0]
    ok = ((df["high"] >= df["low"]) &
          (df["high"] >= df["open"]) & (df["high"] >= df["close"]) &
          (df["low"] <= df["open"]) & (df["low"] <= df["close"]) &
          (df["low"] > 0))
    return df[ok].copy()


def convert_stocks(df: pd.DataFrame, out_dir: Path, limit: Optional[int]) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for thscode, group in df.groupby("thscode", sort=True):
        m = STOCK_CODE_RE.match(str(thscode))
        if not m:
            continue
        code = m.group(1)
        g = group.sort_values("date_ms")
        out = pd.DataFrame({
            # 项目 A股路径：ashare_load 里 time * 1000 后按“朴素 unix 秒”解析并 normalize。
            # 官方 date_ms 是“北京时间零点”= UTC 前一日 16:00，
            # 因此这里补 8 小时，否则项目里日期会整体偏移到前一天。
            "time": (g["date_ms"].to_numpy(np.float64) + 8 * 3600 * 1000) / 1_000_000.0,
            "open": g["open_price"].to_numpy(np.float64),
            "high": g["high_price"].to_numpy(np.float64),
            "low": g["low_price"].to_numpy(np.float64),
            "close": g["close_price"].to_numpy(np.float64),
            # 官方 volume 单位是股；项目 A股口径是手
            "tick_volume": g["volume"].to_numpy(np.float64) / 100.0,
        })
        out = _clean_ohlcv(out)
        out = out.drop_duplicates(subset=["time"], keep="last")
        out = out.sort_values("time").reset_index(drop=True)
        if out.empty:
            continue
        out.to_parquet(out_dir / f"{code}_daily.parquet", index=False)
        written += 1
        if limit and written >= limit:
            break
    return written


def convert_indices(df: pd.DataFrame, out_dir: Path, codes: List[str]) -> int:
    if not codes:
        return 0
    wanted = set(codes)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for thscode, group in df.groupby("thscode", sort=True):
        if str(thscode) not in wanted:
            continue
        g = group.sort_values("date_ms")
        out = pd.DataFrame({
            # 通用加载器把 time 当普通 unix 秒
            "time": g["date_ms"].to_numpy(np.float64) / 1000.0,
            "open": g["open_price"].to_numpy(np.float64),
            "high": g["high_price"].to_numpy(np.float64),
            "low": g["low_price"].to_numpy(np.float64),
            "close": g["close_price"].to_numpy(np.float64),
            "tick_volume": g["volume"].to_numpy(np.float64),
        })
        out = _clean_ohlcv(out)
        out = out.drop_duplicates(subset=["time"], keep="last")
        out = out.sort_values("time").reset_index(drop=True)
        if out.empty:
            continue
        symbol = str(thscode).replace(".", "_")
        out.to_parquet(out_dir / f"{symbol}_D1.parquet", index=False)
        written += 1
    return written


def build_factor_cache(df: pd.DataFrame, factors_path: str, factor_out: str) -> int:
    """用官方复权事件生成项目格式的因子缓存：parquet[code, date, factor]。

    factor 为后复权口径（首根=1），项目 apply_factor 会按 date 前值填充，
    并在界面模式下自动换算成前复权。
    """
    events = _read_parquet(factors_path, FACTOR_COLS, "复权事件 dump")
    for col in FACTOR_COLS[1:]:
        events[col] = pd.to_numeric(events[col], errors="coerce").fillna(0.0)

    # 先把 1000 万行日K按 thscode 分组一次，避免在循环里对全表反复扫描
    price_groups = {
        str(code): g[["date_ms", "close_price"]].sort_values("date_ms")
        for code, g in df.groupby("thscode", sort=False)
    }

    row_codes: List[str] = []
    row_dates: List[pd.Timestamp] = []
    row_factors: List[float] = []

    for thscode, ev in events.groupby("thscode", sort=True):
        m = STOCK_CODE_RE.match(str(thscode))
        if not m:
            continue
        code = m.group(1)
        px = price_groups.get(str(thscode))
        if px is None or px.empty:
            continue

        first_date = _beijing_date(px.iloc[[0]]["date_ms"]).iloc[0]
        row_codes.append(code)
        row_dates.append(first_date)
        row_factors.append(1.0)

        ev = ev.sort_values("ex_date_ms").copy()
        # 取除权日之前最近一根的收盘价
        ev = pd.merge_asof(
            ev,
            px.rename(columns={"date_ms": "ex_date_ms", "close_price": "prev_close"}),
            on="ex_date_ms",
            direction="backward",
            allow_exact_matches=False,
        )
        ev["prev_close"] = pd.to_numeric(ev["prev_close"], errors="coerce")
        ev = ev.dropna(subset=["prev_close"])
        ev = ev[ev["prev_close"] > 0]

        denom = 1.0 + ev["per_share_bonus"] + ev["allotment_ratio"]
        ex_price = (ev["prev_close"] - ev["dividend_per_share"] +
                    ev["allotment_price"] * ev["allotment_ratio"]) / denom
        ratio = (ex_price / ev["prev_close"]).astype(np.float64)
        ok = np.isfinite(ratio) & (ratio > 0)
        ev, ratio = ev.loc[ok].copy(), ratio.loc[ok]

        factor_after = (1.0 / ratio).cumprod().to_numpy(np.float64)
        ev["date"] = _beijing_date(ev["ex_date_ms"])
        row_codes.extend([code] * len(ev))
        row_dates.extend(ev["date"].tolist())
        row_factors.extend(factor_after.tolist())

    rows = {
        "code": row_codes,
        "date": row_dates,
        "factor": row_factors,
    }

    if not row_codes:
        print("[factor] 没有生成任何因子行，跳过", file=sys.stderr)
        return 0

    out = pd.DataFrame(rows).drop_duplicates(subset=["code", "date"], keep="last")
    out = out.sort_values(["code", "date"]).reset_index(drop=True)
    os.makedirs(os.path.dirname(os.path.abspath(factor_out)) or ".", exist_ok=True)
    out.to_parquet(factor_out, index=False)
    print(f"[factor] 写入 {factor_out}: {out['code'].nunique():,} 只, {len(out):,} 行")
    return len(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dump", action="append", required=True,
                    help="Market Dumps 的 parquet 路径，可多次传入（全量 + 增量）")
    ap.add_argument("--out-dir", required=True, help="输出的 K 线数据目录")
    ap.add_argument("--factors", help="可选的复权事件 dump parquet 路径")
    ap.add_argument("--factor-out", default="data/adj_factors_hithink.parquet",
                    help="因子缓存输出路径（不会覆盖项目现有的 data/adj_factors.parquet）")
    ap.add_argument("--index-codes", default="",
                    help="逗号分隔的 thscode，按指数/通用品种输出（如 000001.SH,399001.SZ）")
    ap.add_argument("--limit", type=int, default=0, help="只转换前 N 只个股，用于先验证")
    args = ap.parse_args()

    try:
        df = load_dumps(args.dump)
    except Exception as exc:
        print(f"读取 dump 失败: {exc}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir).expanduser().resolve()
    index_codes = [c.strip() for c in args.index_codes.split(",") if c.strip()]

    n_stock = convert_stocks(df, out_dir, args.limit or None)
    n_index = convert_indices(df, out_dir, index_codes)
    print(f"[convert] 写出 {n_stock} 只个股, {n_index} 个指数 -> {out_dir}")

    if args.factors:
        try:
            build_factor_cache(df, args.factors, args.factor_out)
        except Exception as exc:
            print(f"生成因子缓存失败: {exc}", file=sys.stderr)
            return 3

    print("提示：项目界面里选择数据文件夹时指向该目录；")
    print("      若要用新因子缓存，请把 --factor-out 的文件替换 data/adj_factors.parquet（建议先备份）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
