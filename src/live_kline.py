#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时 / 分钟 K 线数据源（新浪财经公开行情），与本地历史无缝拼接。

背景：同花顺官方 HiThink API 的对外历史 K 线仅提供日线（1d/1w/1mo）与快照，
分钟 K 线（高频动向）暂未开放外部接入；且官方 10 日增量 dump 有 T+1 延迟。
本模块用新浪财经行情补齐：
  - 日线 D1：本地历史 parquet（前复权）+ 新浪最新日线（补齐全天/当日盘中最新）
  - 周线 W1：由实时日线重采样
  - 分钟 M60/M30/M15/M5/M1：新浪分钟 K 线（含当日盘中最新）
所有周期统一返回 local_data_loader 的列格式：
    date, open, high, low, close, volume(手), amount, turn, pct_chg
"""
from __future__ import annotations

import concurrent.futures
import json
import re
import ssl
import threading
import time
import urllib.request
from datetime import datetime
from typing import Dict, Iterable, Optional, Tuple

import numpy as np
import pandas as pd

from src.local_data_loader import load_kline

try:  # 直连 HTTP：绕过继承的失效本地代理（见 scripts/direct_http.py）
    from scripts.direct_http import direct_open
except ImportError:
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(
        _os.path.abspath(__file__))), "scripts"))
    from scripts.direct_http import direct_open

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
SINA_KLINE = "https://quotes.sina.cn/cn/api/jsonp_v2.php/x/CN_MarketDataService.getKLineData"
SCALE = {"D1": 240, "M60": 60, "M30": 30, "M15": 15, "M5": 5, "M1": 1}
DATALEN = {"D1": 12, "M60": 1023, "M30": 1023, "M15": 1023, "M5": 1023, "M1": 1023}
SINA_QUOTES = "https://hq.sinajs.cn/list="
CACHE_TTL_TRADING = 8.0
CACHE_TTL_IDLE = 120.0
QUOTE_TTL_TRADING = 5.0
QUOTE_TTL_IDLE = 60.0
_lock = threading.RLock()
_cache: Dict[Tuple[str, str], Tuple[float, pd.DataFrame, bool]] = {}
_quote_cache: Dict[str, Tuple[float, Dict[str, dict]]] = {}
_snapshot_cache: Dict[Tuple[str, int], Tuple[float, Dict[str, pd.DataFrame]]] = {}


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def sina_code(symbol: str) -> str:
    code = str(symbol).strip()
    if len(code) != 6 or not code.isdigit():
        raise ValueError(f"无效标的代码: {symbol}")
    if code[0] in ("5", "6", "9") or code.startswith(("110", "111", "112", "113")):
        return "sh" + code
    if code[0] in ("4", "8"):
        return "bj" + code
    return "sz" + code


def is_etf(symbol: str) -> bool:
    code = str(symbol).strip()
    return bool(code[:1] in ("5",) or code[:2] in ("15", "16"))


def is_trading_now() -> bool:
    """北京时间周一至周五 09:25-11:35 / 12:55-15:05 视为交易时段。"""
    now = datetime.now().astimezone()
    try:
        import zoneinfo
        now = now.astimezone(zoneinfo.ZoneInfo("Asia/Shanghai"))
    except Exception:
        pass
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 25 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)


def _fetch_sina(symbol: str, scale: int, datalen: int) -> pd.DataFrame:
    url = f"{SINA_KLINE}?symbol={sina_code(symbol)}&scale={scale}&ma=no&datalen={datalen}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with direct_open(req, timeout=6, ctx=_ctx()) as resp:
        text = resp.read().decode("utf-8", "replace")
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b <= a:
        raise ValueError("新浪行情返回为空")
    rows = json.loads(text[a:b + 1])
    if not rows:
        raise ValueError("新浪行情无数据")
    df = pd.DataFrame(rows)
    for c in ("open", "high", "low", "close", "volume", "amount"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df["date"] = pd.to_datetime(df["day"])
    df["volume"] = df["volume"] / 100.0   # 股 → 手，与本地 parquet 一致
    if "amount" not in df.columns:
        df["amount"] = df["close"] * df["volume"] * 100.0
    df["turn"] = 0.0
    df = df.dropna(subset=["date", "open", "high", "low", "close", "volume"])
    df = df[df["volume"] > 0]
    df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")
    df["pct_chg"] = df["close"].pct_change() * 100.0
    df["pct_chg"] = df["pct_chg"].fillna(0.0)
    return df[["date", "open", "high", "low", "close", "volume", "amount", "turn", "pct_chg"]].reset_index(drop=True)


def _quote_ctx():
    ctx = _ctx()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # hq.sinajs.cn 证书链在部分 macOS 环境下不完整
    return ctx


def fetch_realtime_quotes(symbols: Iterable[str], batch_size: int = 400,
                          force: bool = False) -> Dict[str, dict]:
    """新浪批量实时快照（每批最多 400 只，一次 HTTP 请求）。

    返回 {code: {name, date, time, open, high, low, close, prev_close, volume(手), amount}}。
    盘中用它补出「今天」的日线 bar，解决日 K 接口只到前一交易日的问题。
    """
    syms = sorted({str(s).strip() for s in symbols if len(str(s).strip()) == 6 and str(s).strip().isdigit()})
    if not syms:
        return {}
    ttl = QUOTE_TTL_TRADING if is_trading_now() else QUOTE_TTL_IDLE
    now = time.time()
    if not force:
        with _lock:
            hit = _quote_cache.get("all")
            if hit and now - hit[0] < ttl and all(s in hit[1] for s in syms):
                return {s: hit[1][s] for s in syms if s in hit[1]}

    out: Dict[str, dict] = {}
    for i in range(0, len(syms), batch_size):
        chunk = syms[i:i + batch_size]
        codes = []
        for s in chunk:
            try:
                codes.append(sina_code(s))
            except ValueError:
                pass
        if not codes:
            continue
        url = SINA_QUOTES + ",".join(codes)
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Referer": "https://finance.sina.com.cn"})
            with direct_open(req, timeout=8, ctx=_quote_ctx()) as resp:
                text = resp.read().decode("gbk", "replace")
        except Exception:
            continue
        for line in text.splitlines():
            m = re.search(r'hq_str_(\w{2})(\d{6})="([^"]*)"', line)
            if not m:
                continue
            code, fields = m.group(2), m.group(3).split(",")
            if len(fields) < 33 or not fields[3] or float(fields[3] or 0) <= 0:
                continue
            try:
                out[code] = {
                    "name": fields[0],
                    "open": float(fields[1]),
                    "prev_close": float(fields[2]),
                    "close": float(fields[3]),
                    "high": float(fields[4]),
                    "low": float(fields[5]),
                    "volume": float(fields[8]) / 100.0,    # 股 → 手
                    "amount": float(fields[9]),
                    "date": fields[30],
                    "time": fields[31],
                }
            except (ValueError, IndexError):
                continue
    with _lock:
        old = (_quote_cache.get("all") or (0, {}))[1]
        old.update(out)
        _quote_cache["all"] = (time.time(), old)
    return {s: out[s] for s in syms if s in out}


def apply_realtime_bar(df: pd.DataFrame, quote: Optional[dict]) -> pd.DataFrame:
    """把实时快照补成当日日线 bar（date 归一化到自然日）。"""
    if not quote or not quote.get("date") or quote.get("volume", 0) <= 0:
        return df
    try:
        qdate = pd.Timestamp(quote["date"]).normalize()
    except Exception:
        return df
    if not df.empty and pd.notna(df["date"].max()) and qdate <= df["date"].max().normalize():
        return df
    row = {
        "date": qdate, "open": quote["open"], "high": quote["high"],
        "low": quote["low"], "close": quote["close"],
        "volume": quote["volume"], "amount": quote["amount"],
        "turn": 0.0, "pct_chg": (quote["close"] / quote["prev_close"] - 1) * 100
        if quote.get("prev_close") else 0.0,
    }
    return _standardize(pd.concat([df, pd.DataFrame([row])], ignore_index=True))


def _standardize(df: pd.DataFrame) -> pd.DataFrame:
    for c in ("open", "high", "low", "close", "volume", "amount", "turn", "pct_chg"):
        if c not in df.columns:
            df[c] = 0.0
    df = df[df["volume"] > 0].sort_values("date").reset_index(drop=True)
    return df[["date", "open", "high", "low", "close", "volume", "amount", "turn", "pct_chg"]]


def _resample_weekly(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    iso = d["date"].dt.isocalendar()
    d["_wk"] = iso["year"].astype(str) + "-" + iso["week"].astype(str)
    out = d.groupby("_wk", sort=True).agg({
        "date": "max", "open": "first", "high": "max", "low": "min",
        "close": "last", "volume": "sum", "amount": "sum", "turn": "sum",
    })
    out = out[out["volume"] > 0].reset_index(drop=True)
    out["pct_chg"] = out["close"].pct_change() * 100.0
    out["pct_chg"] = out["pct_chg"].fillna(0.0)
    return _standardize(out)


def align_to_local(base: pd.DataFrame, recent: pd.DataFrame) -> pd.DataFrame:
    """把新浪最近日线按本地末日重叠价对齐到前复权口径，再追加本地之后的新 bar。"""
    if recent is None or recent.empty:
        return base
    common = recent[recent["date"] <= base["date"].max()]
    if not common.empty:
        last = common.iloc[-1]
        local = base[base["date"] == last["date"]]
        if not local.empty and last["close"] > 0:
            ratio = float(local["close"].iloc[-1]) / float(last["close"])
            if 0.5 < ratio < 2.0 and abs(ratio - 1.0) > 1e-4:
                recent = recent.copy()
                for c in ("open", "high", "low", "close"):
                    recent[c] = recent[c] * ratio
    add = recent[recent["date"] > base["date"].max()]
    if add.empty:
        return base
    return _standardize(pd.concat([base, add], ignore_index=True))


def load_live_kline(data_dir: str, symbol: str, tf: str = "D1",
                    live: bool = True, force: bool = False) -> Tuple[pd.DataFrame, bool]:
    """返回 (DataFrame, live_ok)。网络异常时自动降级到本地历史，不抛错。"""
    tf = (tf or "D1").strip().upper()
    key = (str(symbol), tf)
    ttl = CACHE_TTL_TRADING if is_trading_now() else CACHE_TTL_IDLE
    now = time.time()
    if not force:
        with _lock:
            hit = _cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1].copy(), hit[2]

    def _fetch_with_retry(scale_key):
        last_err = None
        for _ in range(2):
            try:
                return _fetch_sina(symbol, SCALE[scale_key], DATALEN[scale_key]), True
            except Exception as e:
                last_err = e
        return None, False

    def _try_fetch(symbol, scale_key, datalen):
        for _ in range(2):
            try:
                return _fetch_sina(symbol, SCALE[scale_key], datalen), True
            except Exception:
                pass
        return None, False

    try:
        if tf in ("D1", "W1"):
            base = load_kline(data_dir, symbol, "D1")
            daily = base
            live_ok = False
            if live:
                sina, ok = _fetch_with_retry("D1")
                if ok:
                    if is_etf(symbol):
                        # 官方 ETF dump 历史有缺日（如 513350 缺 2026-11-27/11-30/12-01~12-03），
                        # 导致 KDJ/背离与同花顺不一致。ETF 无复权，新浪日线整段权威：
                        # 用新浪覆盖范围内的 bar 替换本地，更早的保留本地。
                        sina_long, ok2 = _try_fetch(symbol, "D1", 800)
                        if ok2:
                            cut = sina_long["date"].min()
                            old = base[base["date"] < cut]
                            daily = _standardize(pd.concat([old, sina_long], ignore_index=True))
                            live_ok = True
                        else:
                            daily = align_to_local(base, sina)
                            live_ok = True
                    else:
                        # A 股：本地为前复权权威值，仅追加本地最后日期之后的新 bar
                        daily = align_to_local(base, sina)
                        live_ok = True
                # 新浪日 K 接口只到前一交易日；盘中用批量实时快照补出「今天」这根 bar
                if live:
                    q = fetch_realtime_quotes([symbol], force=force).get(str(symbol))
                    if q:
                        before = daily["date"].max()
                        daily = apply_realtime_bar(daily, q)
                        if daily["date"].max() > before:
                            live_ok = True
            result = _resample_weekly(daily) if tf == "W1" else daily
        elif tf in SCALE:
            if not live:
                result = load_kline(data_dir, symbol, tf)
                live_ok = False
            else:
                res, ok = _fetch_with_retry(tf)
                if ok:
                    result, live_ok = res, True
                else:
                    # 分钟线绝不能错用日线数据顶替；优先回退到该周期的旧缓存
                    with _lock:
                        cached = _cache.get(key)
                    if cached:
                        return cached[1].copy(), False
                    raise RuntimeError(f"分钟行情获取失败({tf}): 请稍后重试")
        else:
            result = load_kline(data_dir, symbol, tf)
            live_ok = False
    except FileNotFoundError:
        raise

    with _lock:
        _cache[key] = (time.time(), result.copy(), live_ok)
    return result, live_ok


def build_live_snapshot(symbols: Iterable[str], *, need_daily: Optional[set] = None,
                        force: bool = False, max_workers: int = 32) -> Tuple[Dict[str, pd.DataFrame], Dict[str, dict]]:
    """批量构建实时快照：一次拉全部标的的实时报价 + 并发补最近 12 根日线。

    返回 (recent_daily_by_sym, quotes_by_sym)。供全盘/全ETF/全LOF试跑复用，
    避免每只标的单独发起网络请求；缓存 60 秒（盘中）/ 300 秒（非盘中）。
    """
    syms = sorted({str(s).strip() for s in symbols if len(str(s).strip()) == 6 and str(s).strip().isdigit()})
    ttl = 60.0 if is_trading_now() else 300.0
    import hashlib
    sig = hashlib.md5((",".join(syms) + "|" + ",".join(sorted(need_daily or []))).encode()).hexdigest()
    key = ("snapshot", sig)
    now = time.time()
    if not force:
        with _lock:
            hit = _snapshot_cache.get(key)
            if hit and now - hit[0] < ttl and all(s in hit[1] for s in syms):
                return hit[1], fetch_realtime_quotes(syms)

    quotes = fetch_realtime_quotes(syms, force=force)
    daily_targets = sorted(need_daily if need_daily is not None else syms)
    recent: Dict[str, pd.DataFrame] = {}
    errors = 0

    def _one(sym):
        for _ in range(2):
            try:
                return sym, _fetch_sina(sym, SCALE["D1"], 12)
            except Exception:
                pass
        return sym, None

    if daily_targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            for sym, df in ex.map(_one, daily_targets):
                if df is not None and not df.empty:
                    recent[sym] = df
                else:
                    errors += 1
    for sym, q in quotes.items():
        if sym not in recent:
            recent[sym] = pd.DataFrame(columns=["date", "open", "high", "low", "close",
                                                "volume", "amount", "turn", "pct_chg"])
        recent[sym] = apply_realtime_bar(recent[sym], q)
    with _lock:
        _snapshot_cache[key] = (time.time(), recent)
    return recent, quotes
