#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号可靠性回测引擎。

输入是「试跑历史存档的信号事件」（或按当前指标对历史 K 线新提取的信号事件），
逐笔在信号发生日之后真实行情上计算前瞻收益，验证底背离、共振买、顶背离、
共振卖等信号到底有没有统计意义上的超额收益。

口径说明（避免常见回测陷阱）：
  1. 信号在当日收盘后确认，默认以「次日开盘价」入场（可选信号日收盘价），
     不用信号当日收盘前的未来信息。
  2. 买类信号（底背离/共振买/强势）按做多方向计收益；卖类信号（顶背离/共振卖/弱势）
     按「规避/下跌有效」方向计收益（即取反向收益），两类分开统计，不混算。
  3. 超额收益 = 信号平均前瞻收益 − 同标的全历史同期的平均前瞻收益（个股基准），
     剔除个股自身漂移与牛熊环境的影响。
  4. 同一标的、同一指标、同一方向在冷却期（默认 5 个交易日）内的重复信号只保留第一个，
     避免重叠持仓把样本量虚增。
  5. 止盈/止损按 bar 内最高/最低价保守判定；同一根 bar 同时触及二者时按先止损处理
     （bar 内先后顺序未知，取保守结果）。
"""
from __future__ import annotations

import concurrent.futures
import math
from collections import Counter, defaultdict
from typing import Any

import numpy as np

from src.local_data_loader import load_kline
from src.workbench import instrument_kind, signal_side

DEFAULT_HORIZONS = (3, 5, 10, 20)
MAIN_KINDS = ("底背离", "共振买", "共振卖", "顶背离", "强势", "弱势")


def _round(v, d=3):
    try:
        f = float(v)
        return round(f, d) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _stats(vals: list[float | None], bases: list[float | None] | None = None) -> dict:
    arr = np.array([v for v in vals if v is not None and math.isfinite(v)], dtype=float)
    n = len(arr)
    out = {
        "n": n, "win_rate": None, "avg": None, "median": None, "std": None,
        "p25": None, "p75": None, "best": None, "worst": None,
        "t_stat": None, "baseline": None, "excess": None,
    }
    if not n:
        return out
    avg = float(arr.mean())
    std = float(arr.std(ddof=1)) if n > 1 else 0.0
    out.update({
        "win_rate": _round(float((arr > 0).mean() * 100), 2),
        "avg": _round(avg),
        "median": _round(float(np.median(arr))),
        "std": _round(std),
        "p25": _round(float(np.percentile(arr, 25))),
        "p75": _round(float(np.percentile(arr, 75))),
        "best": _round(float(arr.max())),
        "worst": _round(float(arr.min())),
        "t_stat": _round(avg / (std / math.sqrt(n)), 2) if std > 0 else None,
    })
    if bases:
        b_pairs = [(v, b) for v, b in zip(vals, bases)
                   if v is not None and b is not None and math.isfinite(v) and math.isfinite(b)]
        if b_pairs:
            b = np.array([x[1] for x in b_pairs], dtype=float)
            out["baseline"] = _round(float(b.mean()))
            out["excess"] = _round(avg - float(b.mean()))
    return out


def _group_stats(trades: list[dict], horizons: tuple[int, ...], main_h: int) -> dict:
    out = {"n": len(trades)}
    for h in horizons:
        key = f"ret_{h}"
        out[key] = _stats([t.get(key) for t in trades], [t.get(f"base_{h}") for t in trades])
    outcomes = [t.get("outcome_ret") for t in trades if t.get("outcome_ret") is not None]
    if outcomes:
        pos = sum(x for x in outcomes if x > 0)
        neg = -sum(x for x in outcomes if x < 0)
        out["tp_sl"] = {
            "n": len(outcomes),
            "tp_rate": _round(sum(1 for t in trades if t.get("outcome") == "tp") / len(outcomes) * 100, 2),
            "sl_rate": _round(sum(1 for t in trades if t.get("outcome") == "sl") / len(outcomes) * 100, 2),
            "timeout_rate": _round(sum(1 for t in trades if t.get("outcome") == "timeout") / len(outcomes) * 100, 2),
            "expectancy": _round(sum(outcomes) / len(outcomes)),
            "profit_factor": _round(pos / neg, 3) if neg > 0 else (None if pos <= 0 else 999.0),
        }
    else:
        out["tp_sl"] = None
    m = out.get(f"ret_{main_h}", {})
    n = m.get("n") or 0
    wr = m.get("win_rate")
    ex = m.get("excess")
    t = m.get("t_stat")
    if n < 15:
        verdict, score = "样本不足", None
    else:
        score = (wr - 50) * 0.5 + (ex or 0) * 8 + min(abs(t or 0), 4) * 3 * (1 if (ex or 0) >= 0 else -1)
        if (ex or 0) >= 1.0 and (t or 0) >= 2.0 and wr >= 53:
            verdict = "较强"
        elif (ex or 0) >= 0.3 and wr >= 51:
            verdict = "中等"
        elif (ex or 0) <= -0.5 or wr < 47:
            verdict = "偏弱 / 反向"
        else:
            verdict = "一般（接近随机）"
    out["verdict"] = verdict
    out["reliability_score"] = _round(score, 2)
    return out


def backtest_events(events: list[dict], data_dir: str, *,
                    horizons: tuple[int, ...] | list[int] = DEFAULT_HORIZONS,
                    main_horizon: int | None = None,
                    entry: str = "next_open",
                    tp: float | None = None, sl: float | None = None,
                    cooldown: int = 5,
                    kinds: list[str] | None = None,
                    indicators: list[str] | None = None,
                    instruments: list[str] | None = None,
                    start_date: str | None = None, end_date: str | None = None,
                    max_workers: int = 8, max_trades: int = 4000) -> dict:
    """对信号事件逐笔回测，返回分组统计与逐笔明细。"""
    horizons = tuple(sorted({int(h) for h in horizons if 1 <= int(h) <= 60})) or DEFAULT_HORIZONS
    max_h = max(horizons)
    main_h = int(main_horizon) if main_horizon in horizons else (
        5 if 5 in horizons else horizons[len(horizons) // 2])
    entry = "close" if entry == "close" else "next_open"
    cooldown = max(0, min(60, int(cooldown or 0)))
    tp = float(tp) if tp is not None and float(tp) > 0 else None
    sl = float(sl) if sl is not None and float(sl) > 0 else None
    kinds = set(kinds or []) or None
    indicators = set(indicators or []) or None
    instruments = set(instruments or []) or None
    start_date = (start_date or "")[:10] or None
    end_date = (end_date or "")[:10] or None

    raw_count = len(events or [])
    filtered: list[dict] = []
    for e in events or []:
        d = str(e.get("date") or "")[:10]
        if not d or not e.get("symbol"):
            continue
        if start_date and d < start_date:
            continue
        if end_date and d > end_date:
            continue
        if kinds and e.get("kind") not in kinds:
            continue
        if indicators and e.get("indicator_id") not in indicators:
            continue
        if instruments and instrument_kind(e.get("symbol"), e.get("name") or "") not in instruments:
            continue
        filtered.append(e)

    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for e in filtered:
        by_symbol[str(e["symbol"])].append(e)

    def _process(sym: str, evs: list[dict]):
        try:
            df = load_kline(data_dir, sym, "D1")
        except Exception:
            return [], 0, {"symbol": sym, "reason": "无本地日线"}
        if len(df) < max_h + 3:
            return [], 0, {"symbol": sym, "reason": "数据不足"}

        dates = df["date"].astype(str).str[:10].tolist()
        idx_of = {d: i for i, d in enumerate(dates)}
        o = df["open"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy()
        c = df["close"].astype(float).to_numpy()
        n = len(df)

        # 个股基准：全历史每一天的 h 日前瞻多头收益均值（向量化）
        base = {}
        for hh in horizons:
            if n > hh + 1:
                base[hh] = float(np.mean((c[hh:] / c[:-hh] - 1.0) * 100.0))
            else:
                base[hh] = None

        evs = sorted(evs, key=lambda x: (idx_of.get(str(x.get("date", ""))[:10], 10 ** 9),
                                         x.get("indicator_id") or "", x.get("kind") or ""))
        last_seen: dict[tuple[str, str], int] = {}
        trades = []
        skipped = 0
        name = evs[0].get("name") or sym
        inst = instrument_kind(sym, name)

        for e in evs:
            d = str(e.get("date") or "")[:10]
            i = idx_of.get(d)
            if i is None:
                skipped += 1
                continue
            side = e.get("side") or signal_side(e)
            sign = -1.0 if side == "sell" else 1.0
            dedup_key = (e.get("indicator_id") or "", side or "buy")
            if cooldown and i - last_seen.get(dedup_key, -10 ** 9) < cooldown:
                skipped += 1
                continue
            last_seen[dedup_key] = i

            entry_idx = i if entry == "close" else i + 1
            if entry_idx >= n:
                skipped += 1  # 信号在最后一根 K 线，还没有未来数据
                continue
            ep = float(c[i] if entry == "close" else o[entry_idx])
            if not math.isfinite(ep) or ep <= 0:
                skipped += 1
                continue

            t = {
                "symbol": sym, "name": name, "kind": e.get("kind") or "信号",
                "side": side, "instrument": inst,
                "indicator_id": e.get("indicator_id") or "",
                "indicator_name": e.get("indicator_name") or "",
                "date": d, "entry_date": dates[entry_idx],
                "entry_price": _round(ep),
                "signal_price": _round(e.get("price")),
                "signal_bar": e.get("bar"),
            }

            for hh in horizons:
                j = entry_idx + hh
                if j < n and ep > 0:
                    raw = (c[j] / ep - 1.0) * 100.0
                    t[f"ret_{hh}"] = _round(raw * sign)
                    t[f"raw_ret_{hh}"] = _round(raw)
                    t[f"base_{hh}"] = _round((base[hh] or 0.0) * sign) if base[hh] is not None else None
                else:
                    t[f"ret_{hh}"] = None
                    t[f"raw_ret_{hh}"] = None
                    t[f"base_{hh}"] = None

            end_idx = min(entry_idx + max_h, n - 1)
            if end_idx > entry_idx:
                seg_h = h[entry_idx:end_idx + 1]
                seg_l = l[entry_idx:end_idx + 1]
                if sign > 0:
                    mfe = (float(np.max(seg_h)) / ep - 1.0) * 100.0
                    mae = (float(np.min(seg_l)) / ep - 1.0) * 100.0
                else:
                    mfe = (1.0 - float(np.min(seg_l)) / ep) * 100.0
                    mae = (1.0 - float(np.max(seg_h)) / ep) * 100.0
                t["mfe"] = _round(mfe)
                t["mae"] = _round(mae)

            if tp is not None or sl is not None:
                outcome, out_ret = None, None
                for k in range(entry_idx, end_idx + 1):
                    hi, lo = float(h[k]), float(l[k])
                    hit_tp = (tp is not None and
                              (hi >= ep * (1 + tp / 100) if sign > 0 else lo <= ep * (1 - tp / 100)))
                    hit_sl = (sl is not None and
                              (lo <= ep * (1 - sl / 100) if sign > 0 else hi >= ep * (1 + sl / 100)))
                    if hit_sl:  # 保守：同 bar 先止损
                        outcome, out_ret = "sl", -sl
                        break
                    if hit_tp:
                        outcome, out_ret = "tp", tp
                        break
                if outcome is None:
                    outcome = "timeout"
                    j = min(entry_idx + max_h, n - 1)
                    out_ret = (c[j] / ep - 1.0) * 100.0 * sign if j > entry_idx else 0.0
                t["outcome"] = outcome
                t["outcome_ret"] = _round(out_ret)
            trades.append(t)
        return trades, skipped, None

    trades: list[dict] = []
    skipped = 0
    errs: list[dict] = []
    syms = sorted(by_symbol.keys())
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_process, s, by_symbol[s]): s for s in syms}
        for f in concurrent.futures.as_completed(futs):
            try:
                tr, sk, err = f.result()
                trades.extend(tr); skipped += sk
                if err:
                    errs.append(err)
            except Exception as e:
                errs.append({"symbol": futs[f], "reason": str(e)[:120]})

    trades.sort(key=lambda x: (x["date"], x["symbol"], x["kind"]))
    total_trades = len(trades)
    trades = trades[:max_trades]

    by_kind = {}
    order = [k for k in MAIN_KINDS if any(t["kind"] == k for t in trades)]
    order += sorted({t["kind"] for t in trades} - set(order))
    for k in order:
        by_kind[k] = _group_stats([t for t in trades if t["kind"] == k], horizons, main_h)
    by_kind["__ALL__"] = _group_stats(trades, horizons, main_h)
    for side in ("buy", "sell"):
        sub = [t for t in trades if t["side"] == side]
        if sub:
            by_kind[f"SIDE_{side}"] = _group_stats(sub, horizons, main_h)

    by_indicator = {}
    for iid in sorted({t["indicator_id"] for t in trades if t["indicator_id"]}):
        by_indicator[iid] = _group_stats([t for t in trades if t["indicator_id"] == iid], horizons, main_h)

    by_instrument = {}
    for inst in ("A股", "ETF", "LOF"):
        sub = [t for t in trades if t["instrument"] == inst]
        if sub:
            by_instrument[inst] = _group_stats(sub, horizons, main_h)

    by_month = {}
    for ym in sorted({t["date"][:7] for t in trades}):
        by_month[ym] = _group_stats([t for t in trades if t["date"][:7] == ym], horizons, main_h)

    sym_counter = Counter(t["symbol"] for t in trades)
    by_symbol = []
    for sym, cnt in sym_counter.most_common(40):
        sub = [t for t in trades if t["symbol"] == sym]
        st = _group_stats(sub, horizons, main_h)
        by_symbol.append({
            "symbol": sym, "name": sub[0]["name"], "instrument": sub[0]["instrument"],
            **st,
        })
    by_symbol.sort(key=lambda x: (-(x.get(f"ret_{main_h}", {}).get("excess") or -999), -x["n"]))

    dates = [t["date"] for t in trades]
    summary = {
        "ok": True,
        "raw_signals": raw_count,
        "filtered_signals": len(filtered),
        "valid_trades": total_trades,
        "detail_trades": len(trades),
        "skipped": skipped,
        "symbol_files": len(syms),
        "errors": errs[:20],
        "period": {"start": min(dates) if dates else "", "end": max(dates) if dates else ""},
        "params": {
            "horizons": list(horizons), "main_horizon": main_h, "entry": entry,
            "tp": tp, "sl": sl, "cooldown": cooldown,
            "kinds": sorted(kinds) if kinds else [],
            "indicators": sorted(indicators) if indicators else [],
            "instruments": sorted(instruments) if instruments else [],
            "start_date": start_date, "end_date": end_date,
        },
        "method": (
            "信号收盘确认后按「次日开盘价」入场（可选当日收盘），买类信号看涨、卖类信号看跌；"
            "超额收益 = 信号平均前瞻收益 − 同标的全历史平均前瞻收益；"
            "同标的同指标同方向在冷却期内只计首个信号；止盈止损同 bar 同时触发按先止损保守处理。"
        ),
    }
    return {
        "summary": summary, "overall": by_kind["__ALL__"],
        "by_kind": by_kind, "by_indicator": by_indicator,
        "by_instrument": by_instrument, "by_month": by_month,
        "by_symbol": by_symbol, "trades": trades,
    }


def extract_events_from_history(tid: str) -> tuple[list[dict], dict]:
    """从试跑历史存档读取信号事件与 meta。"""
    from src import trial_history
    rec = trial_history.get_trial(tid, include_results=False, include_events=True)
    if not rec:
        return [], {}
    return rec.get("signal_events") or [], rec.get("meta") or {}


def backtest_history(tid: str, data_dir: str, **kwargs) -> dict:
    events, meta = extract_events_from_history(tid)
    if not events:
        return {"ok": False, "error": "该试跑历史没有可回测的信号事件"}
    rep = backtest_events(events, data_dir, **kwargs)
    rep["source"] = {"type": "history", "history_id": tid, "meta": meta}
    return rep


def backtest_formula(data_dir: str, indicator: dict, symbols: list[str], *,
                     source: str | None = None, tf: str = "D1", bars: int = 1229,
                     live: bool = False, extra_indicators: list[dict] | None = None,
                     **kwargs) -> dict:
    """按当前指标对指定范围重新提取全历史信号并回测（不依赖已有试跑存档）。

    与 iter_trial 共用 evaluate_formula / signal_events，口径完全一致，
    区别是不计算 scan_metrics 与实时行情，因此更快、更适合验证指标本身。
    """
    from src import workbench as wb
    import concurrent.futures

    all_inds = [indicator]
    seen = {indicator["id"]}
    for ex in (extra_indicators or []):
        if ex.get("id") not in seen and ex.get("trial", True):
            seen.add(ex["id"])
            all_inds.append(ex)
    names = wb.stock_names()
    src = source or indicator["source"]

    def _extract(sym):
        df = wb._trial_df(data_dir, sym, tf, {}, {}, False)
        if len(df) < 40:
            return []
        nm = names.get(sym, sym)
        out = []
        for idx, ind in enumerate(all_inds):
            use_src = src if idx == 0 else ind["source"]
            ev = wb.evaluate_formula(use_src, df, bars=bars)
            if ev["ok"]:
                out.extend(wb.signal_events(ev["signals"], sym, nm, ind))
        return out

    events = []
    syms = list(dict.fromkeys(symbols))[:10000]
    workers = 8 if len(syms) > 25 else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for evs in ex.map(_extract, syms):
            events.extend(evs)
    rep = backtest_events(events, data_dir, **kwargs)
    rep["source"] = {
        "type": "formula", "indicator": indicator["id"],
        "indicators": [{"id": i["id"], "name": i["name"]} for i in all_inds],
        "tf": tf, "bars": bars, "symbols": len(syms),
    }
    return rep
