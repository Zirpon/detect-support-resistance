#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""指标工作台核心：指标注册表、同花顺公式校对、收藏夹、行业板块与试跑。

所有指标统一以同花顺公式（.tdx）存储，按 kind 决定渲染位置：
  - overlay  : 均线/信号绘制在主 K 线图上（如 Martin）
  - subchart : 曲线/柱/信号绘制在 K 线下方副图（如兜师姐 MACD+KDJ）
以后新增指标只需往 data/indicators/ 放一个 .tdx 并在 _meta.json 注册即可。
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from src.tdx_formula import TDXEngine
from src.live_kline import (align_to_local, apply_realtime_bar, build_live_snapshot,
                            is_etf, load_live_kline, _resample_weekly)
from src.local_data_loader import load_kline
from src.scan_metrics import scan_metrics

ROOT = Path(__file__).resolve().parent.parent
IND_DIR = ROOT / "data" / "indicators"
META_FILE = IND_DIR / "_meta.json"
FAV_FILE = ROOT / "data" / "favorites.json"
IND_FILE = ROOT / "data" / "industries.json"
NAMES_FILE = ROOT / "data" / "stock_names.json"

_lock = threading.RLock()


def _read_json(path: Path, default: Any):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def stock_names() -> dict[str, str]:
    return _read_json(NAMES_FILE, {})


# ---------------------------------------------------------------------------
# 指标注册表
# ---------------------------------------------------------------------------
def list_indicators() -> list[dict]:
    meta = _read_json(META_FILE, {})
    out = []
    seen = set()
    for iid, m in meta.items():
        fp = IND_DIR / m["file"]
        if not fp.exists():
            continue
        seen.add(m["file"])
        out.append({
            "id": iid, "name": m.get("name", iid), "kind": m.get("kind", "subchart"),
            "visual": bool(m.get("visual")), "description": m.get("description", ""),
            # trial=false 的指标不参与批量试跑，只在图表里开独立副图窗口
            "trial": bool(m.get("trial", True)),
            "params": m.get("params", {}), "source": fp.read_text(encoding="utf-8"),
            "file": m["file"],
        })
    # data/indicators/ 下未注册的 .tdx 自动发现，按内容推断类型
    for fp in sorted(IND_DIR.glob("*.tdx")):
        if fp.name in seen:
            continue
        src = fp.read_text(encoding="utf-8")
        has_out = bool(re.search(r"^\s*[\w\u4e00-\u9fff]+\s*:\s*[^=]", src, re.M))
        kind = "subchart" if has_out else "overlay"
        out.append({
            "id": fp.stem, "name": fp.stem, "kind": kind, "visual": False, "trial": True,
            "description": "自动发现的同花顺公式", "params": {}, "source": src, "file": fp.name,
        })
    return out


def get_indicator(iid: str) -> dict | None:
    return next((x for x in list_indicators() if x["id"] == iid), None)


def validate_source(source: str) -> dict:
    eng = TDXEngine(source)
    errs = eng.validate()
    return {"ok": not errs, "errors": errs}


def save_indicator(iid: str, *, source: str | None = None, params: dict | None = None,
                   name: str | None = None, kind: str | None = None) -> dict:
    with _lock:
        meta = _read_json(META_FILE, {})
        item = meta.get(iid)
        if item is None:
            fname = re.sub(r"[\\/:*?\"<>|]", "_", name or iid) + ".tdx"
            item = {"name": name or iid, "kind": kind or "subchart", "file": fname,
                    "visual": False, "description": "", "params": {}}
            meta[iid] = item
        if source is not None:
            v = validate_source(source)
            if not v["ok"]:
                return {"ok": False, "errors": v["errors"]}
            (IND_DIR / item["file"]).write_text(source, encoding="utf-8")
        if params is not None:
            item["params"] = params
        if name is not None:
            item["name"] = name
        if kind is not None:
            item["kind"] = kind
        _write_json(META_FILE, meta)
        return {"ok": True, "indicator": get_indicator(iid)}


def delete_indicator(iid: str) -> dict:
    with _lock:
        meta = _read_json(META_FILE, {})
        item = meta.pop(iid, None)
        if not item:
            return {"ok": False, "error": "指标不存在"}
        try:
            (IND_DIR / item["file"]).unlink()
        except OSError:
            pass
        _write_json(META_FILE, meta)
        return {"ok": True}


# ---------------------------------------------------------------------------
# 收藏夹
# ---------------------------------------------------------------------------
def get_favorites() -> list[str]:
    d = _read_json(FAV_FILE, [])
    return [str(x) for x in d] if isinstance(d, list) else []


def set_favorites(symbols: list[str]) -> list[str]:
    out = []
    for s in symbols:
        s = str(s).strip()
        if s and s not in out:
            out.append(s)
    with _lock:
        _write_json(FAV_FILE, out)
    return out


# ---------------------------------------------------------------------------
# 行业板块与品种分类
# ---------------------------------------------------------------------------
def get_industries() -> dict:
    d = _read_json(IND_FILE, {"tree": [], "stock_map": {}})
    return {"tree": d.get("tree", []), "stock_map": d.get("stock_map", {})}


def instrument_kind(symbol: str, name: str = "") -> str:
    """A股 / ETF / LOF 分类（LOF 优先于 ETF 判断，避免 XXETF联接LOF 误分）。"""
    code = str(symbol).strip()
    nm = (name or "").upper()
    if code.startswith("16") or "LOF" in nm:
        return "LOF"
    if code.startswith(("51", "52", "56", "58", "159", "158")) or "ETF" in nm:
        return "ETF"
    return "A股"


def sector_of(symbol: str, stock_map: dict | None = None) -> str:
    """板块归属：ETF/LOF 返回空字符串（不显示板块）。"""
    if instrument_kind(symbol, (stock_names().get(symbol) or "")) != "A股":
        return ""
    lv = (stock_map or get_industries()["stock_map"]).get(str(symbol)) or []
    return " / ".join([x for x in lv[:2] if x])


SCOPE_LABELS = {
    "manual": "手动标的",
    "favorite": "收藏单选",
    "favorites_all": "收藏夹全部",
    "industry_l1": "一级行业",
    "industry_l2": "二级行业",
    "all": "全品种",
    "all_stock": "全盘 A股",
    "all_etf": "全 ETF",
    "all_lof": "全 LOF",
}


def resolve_symbols(scope: dict, available: dict | None = None) -> list[str]:
    """把试跑范围解析为品种代码列表。available 为 data_dir 下可用品种映射。"""
    mode = (scope or {}).get("mode", "manual")
    industries = get_industries()["stock_map"]
    favs = get_favorites()
    names = stock_names()
    avail = list((available or {}).keys())
    if mode == "manual":
        raw = (scope or {}).get("symbols") or []
        if isinstance(raw, str):
            raw = [x for x in re.split(r"[,，\s]+", raw) if x]
        syms = [str(x).strip() for x in raw if str(x).strip()]
    elif mode == "favorite":
        syms = [str((scope or {}).get("symbol") or "").strip()]
    elif mode == "favorites_all":
        syms = list(favs)
    elif mode in ("industry_l1", "industry_l2"):
        target = str((scope or {}).get("name") or "").strip()
        idx = 0 if mode == "industry_l1" else 1
        syms = [s for s, lv in industries.items() if len(lv) > idx and lv[idx] == target and s in (available or {})]
    elif mode == "all":
        syms = avail
    elif mode in ("all_stock", "all_etf", "all_lof"):
        want = {"all_stock": "A股", "all_etf": "ETF", "all_lof": "LOF"}[mode]
        syms = [s for s in avail if instrument_kind(s, names.get(s, "")) == want]
    else:
        syms = []
    out = []
    for s in syms:
        if s not in out:
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# 求值（统一信号口径）
# ---------------------------------------------------------------------------
ICON_LABELS = {1: "共振买", 2: "共振卖", 3: "底背离", 4: "顶背离"}
BUY_WORDS = ("买", "底背离", "强势")
SELL_WORDS = ("卖", "顶背离", "弱势")


def signal_kind(s: dict) -> str:
    """统一信号名称：优先 DRAWICON 编号，其次 DRAWTEXT 文案，最后 STICKLINE 状态。"""
    if s.get("icon"):
        return ICON_LABELS.get(int(s["icon"]), s.get("label") or "信号")
    return str(s.get("label") or s.get("text") or "信号").strip()


def signal_side(s: dict) -> str | None:
    k = signal_kind(s)
    if any(w in k for w in BUY_WORDS):
        return "buy"
    if any(w in k for w in SELL_WORDS):
        return "sell"
    return None


def signal_badge(s: dict) -> str:
    return signal_kind(s)


def summarize_signals(signals: list[dict], n_bars: int) -> dict:
    """统计做多/做空信号、底背离/顶背离、最新 K 线图标与最近信号。

    同一根 K 线上 DRAWICON 与配套 DRAWTEXT 表示同一个信号，按 (bar, 名称) 去重，
    避免把「共振买」图标和「共振买」文字重复计数。
    """
    prio = {"drawicon": 0, "drawtext": 1, "stickline": 2}
    dedup: dict[tuple[int, str], dict] = {}
    for s in signals:
        k = signal_kind(s)
        key = (int(s.get("bar", 0)), k)
        old = dedup.get(key)
        if old is None or prio.get(s.get("type", ""), 9) < prio.get(old.get("type", ""), 9):
            dedup[key] = s
    items = sorted(dedup.values(), key=lambda x: int(x.get("bar", 0)))

    # 买入/卖出信号只统计离散的图标信号（共振买/卖、底背离/顶背离等），
    # STICKLINE 的「强势/弱势」是连续状态柱，单独计数不计入买卖信号。
    n_buy = n_sell = n_bottom = n_top = n_res_buy = n_res_sell = n_strong = n_weak = 0
    last_buy_bar = last_div_bar = -10 ** 9
    for s in items:
        k = signal_kind(s)
        bar = int(s.get("bar", 0))
        if "底背离" in k:
            n_bottom += 1
            n_buy += 1
            last_div_bar = max(last_div_bar, bar)
            last_buy_bar = max(last_buy_bar, bar)
        elif "顶背离" in k:
            n_top += 1
            n_sell += 1
        elif "买" in k:
            n_res_buy += 1
            n_buy += 1
            last_buy_bar = max(last_buy_bar, bar)
        elif "卖" in k:
            n_res_sell += 1
            n_sell += 1
        elif "强势" in k:
            n_strong += 1
        elif "弱势" in k:
            n_weak += 1

    last_bar = n_bars - 1
    last_kinds = list(dict.fromkeys(signal_kind(s) for s in items if int(s.get("bar", 0)) == last_bar))
    recent = items[-1] if items else None
    recent_signal = ({
        "label": signal_kind(recent), "date": str(recent.get("date", ""))[:10],
        "side": signal_side(recent), "type": recent.get("type", ""),
    } if recent else None)
    return {
        "n_buy": n_buy, "n_sell": n_sell,
        "n_bottom_div": n_bottom, "n_top_div": n_top,
        "n_res_buy": n_res_buy, "n_res_sell": n_res_sell,
        "n_strong": n_strong, "n_weak": n_weak,
        "last_bar_signals": last_kinds,
        "last_signal_key": "|".join(last_kinds) if last_kinds else "",
        "dist_last_buy": last_bar - last_buy_bar,
        "dist_last_div": last_bar - last_div_bar,
        "recent_signal": recent_signal,
        "latest_signal": recent_signal,   # 兼容旧字段名
    }


def signal_events(formula_events: list[dict], symbol: str, name: str, indicator: dict) -> list[dict]:
    """把公式求值的原始信号转成可落库、可回测的信号事件明细。

    与 summarize_signals 使用同一套去重口径：同一根 K 线上的 DRAWICON 与配套
    DRAWTEXT 视为同一个信号，优先保留 DRAWICON 的原始价格。
    只保留离散信号（DRAWICON / DRAWTEXT）；STICKLINE 连续状态柱不计入。
    """
    prio = {"drawicon": 0, "drawtext": 1, "stickline": 2}
    dedup: dict[tuple[int, str], dict] = {}
    for s in formula_events:
        k = signal_kind(s)
        key = (int(s.get("bar", 0)), k)
        old = dedup.get(key)
        if old is None or prio.get(s.get("type", ""), 9) < prio.get(old.get("type", ""), 9):
            dedup[key] = s
    out = []
    for s in sorted(dedup.values(), key=lambda x: int(x.get("bar", 0))):
        # STICKLINE 的「强势/弱势」是逐 bar 连续状态柱，不是离散买卖信号，
        # 不纳入历史信号事件与回测样本（避免把每日状态当成一次独立信号）。
        if s.get("type") == "stickline":
            continue
        out.append({
            "symbol": symbol, "name": name,
            "date": str(s.get("date", ""))[:10],
            "kind": signal_kind(s), "side": signal_side(s),
            "type": s.get("type", ""),
            "price": _clean(s.get("price")),
            "indicator_id": indicator["id"],
            "indicator_name": indicator["name"],
        })
    return out


def long_priority(row: dict) -> tuple:
    """A股做多优先排序：最新K线底背离 > 最新K线共振买 > 近3根底背离 > …"""
    last = set(row.get("last_bar_signals") or [])
    if "底背离" in last:
        tier = 0
    elif "共振买" in last or "买" in last:
        tier = 1
    elif "强势" in last:
        tier = 2
    elif row.get("dist_last_div", 9999) <= 3:
        tier = 3
    elif row.get("dist_last_buy", 9999) <= 3:
        tier = 4
    elif row.get("n_bottom_div", 0) > 0:
        tier = 5
    elif row.get("n_buy", 0) > 0:
        tier = 6
    else:
        tier = 7
    return (tier, -(row.get("long_score") or 0),
            -(row.get("n_bottom_div", 0) * 3 + row.get("n_buy", 0)),
            -(row.get("n_buy", 0) - row.get("n_sell", 0)))


def _clean(v):
    try:
        f = float(v)
        return round(f, 6) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def kline_payload(df, bars: int = 730) -> dict:
    n = min(bars, len(df))
    sub = df.iloc[-n:]
    return {
        "dates": [str(x) for x in sub["date"].astype(str)],
        "open": [_clean(x) for x in sub["open"]],
        "high": [_clean(x) for x in sub["high"]],
        "low": [_clean(x) for x in sub["low"]],
        "close": [_clean(x) for x in sub["close"]],
        "volume": [_clean(x) for x in (sub["volume"] if "volume" in sub.columns else np.zeros(n))],
        "amount": [_clean(x) for x in sub["amount"]] if "amount" in sub.columns else None,
        "turn": [_clean(x) for x in sub["turn"]] if "turn" in sub.columns else None,
    }


def evaluate_formula(source: str, df, bars: int = 730) -> dict:
    """用 TDXEngine 计算输出序列、信号与参考线，只保留最后 bars 根以控制体积。"""
    eng = TDXEngine(source)
    errs = eng.validate()
    if errs:
        return {"ok": False, "errors": errs}
    res = eng.evaluate(df)
    if res.errors:
        return {"ok": False, "errors": res.errors}
    start = max(0, len(df) - bars)
    dates = df["date"].astype(str).tolist()
    series = []
    for name, obj in res.outputs.items():
        vals = obj["values"]
        series.append({
            "name": name, "color": obj["color"],
            "values": [_clean(v) for v in vals[start:]],
        })
    signals = []
    for s in res.signals:
        if s["bar"] < start:
            continue
        item = {
            "bar": s["bar"] - start, "date": dates[s["bar"]], "type": s["type"],
            "label": s.get("label", ""), "price": _clean(s.get("price")),
            "color": s.get("color", "#2563eb"),
        }
        if "icon" in s:
            item["icon"] = s["icon"]
        if "text" in s:
            item["text"] = s["text"]
        if "p1" in s:
            item["p1"] = _clean(s["p1"]); item["p2"] = _clean(s["p2"])
        signals.append(item)
    return {
        "ok": True, "bars": len(df) - start, "series": series,
        "signals": signals, "reference_lines": res.reference_lines,
    }


def _trial_df(data_dir, sym, tf, snapshot, quotes, live: bool):
    """取单只标的最新 K 线：批量时用实时快照一次补齐，避免逐只发网络请求。"""
    if tf in ("D1", "W1"):
        base = load_kline(data_dir, sym, "D1")
        if live:
            rec = (snapshot or {}).get(sym)
            if rec is not None and not rec.empty:
                if is_etf(sym):
                    # ETF/LOF 无复权，新浪最近日线整段替换本地，修复官方 dump 缺日
                    cut = rec["date"].min()
                    old = base[base["date"] < cut]
                    df = _resample_weekly(pd_concat([old, rec])) if tf == "W1" else pd_concat([old, rec])
                    # _standardize 在 pd_concat 内完成
                    return df
                df = align_to_local(base, rec)
            else:
                q = (quotes or {}).get(sym)
                df = apply_realtime_bar(base, q) if q else base
        else:
            df = base
        return _resample_weekly(df) if tf == "W1" else df
    if live and tf in ("M1", "M5", "M15", "M30", "M60"):
        return load_live_kline(data_dir, sym, tf)[0]
    return load_kline(data_dir, sym, tf)


def pd_concat(frames):
    import pandas as pd
    from src.live_kline import _standardize
    return _standardize(pd.concat(frames, ignore_index=True))


def iter_trial(data_dir: str, indicator: dict, symbols: list[str], tf: str = "D1",
               bars: int = 730, source: str | None = None, params: dict | None = None,
               max_symbols: int = 10000, live: bool = True, scope: dict | None = None,
               extra_indicators: list[dict] | None = None, sink: dict | None = None):
    """流式试跑：产出 start / progress / done 事件，供前端实时显示进度条。

    多指标联合试跑：
      - indicator         : 主指标（编辑器当前打开的那个），source 覆盖只作用于它
      - extra_indicators  : 其余同时勾选的指标，一并求值，结果按指标分组展示
      - 指标 meta 里 trial=False 的（如「最低最高」）不参与批量试跑，
        只在图表中单独开副图窗口显示，不产生信号列
    """
    import time
    names = stock_names()
    stock_map = get_industries()["stock_map"]
    syms = symbols[:max_symbols]
    src = source or indicator["source"]
    kind = indicator["kind"]
    bulk = len(syms) > 25
    total = len(syms)
    label = SCOPE_LABELS.get((scope or {}).get("mode", ""), "自定义范围")
    if (scope or {}).get("name"):
        label += " · " + str(scope["name"])
    yield {"event": "start", "total": total, "scope": label}

    # 组装所有参与试跑的指标：主指标在前，其余按勾选顺序
    all_inds = [indicator]
    seen_ids = {indicator["id"]}
    for extra in (extra_indicators or []):
        if extra.get("id") in seen_ids:
            continue
        if not extra.get("trial", True):
            continue
        seen_ids.add(extra["id"])
        all_inds.append(extra)

    snapshot: dict = {}
    quotes: dict = {}
    if live and tf in ("D1", "W1"):
        need_daily = {s for s in syms if instrument_kind(s, names.get(s, "")) == "A股"}
        if bulk:
            yield {"event": "progress", "stage": "sync", "done": 0, "total": total,
                   "message": f"正在同步实时行情（{len(syms)} 只）…"}
        snapshot, quotes = build_live_snapshot(syms, need_daily=need_daily,
                                               max_workers=32 if bulk else 8)

    results: list[dict] = []
    errors: list[dict] = []
    done = 0
    last_emit = 0.0

    def _one(sym):
        df = _trial_df(data_dir, sym, tf, snapshot, quotes, live)
        if len(df) < 30:
            return None, [], {"symbol": sym, "reason": f"数据不足({len(df)})"}
        nm = names.get(sym, sym)
        scan = scan_metrics(df, sym, n_zones=3, direction="long", tf=tf, name=nm)

        # 逐指标求值：主指标 + 其他勾选指标
        groups = []
        events = []
        for idx, ind in enumerate(all_inds):
            use_src = src if idx == 0 else ind["source"]
            ev = evaluate_formula(use_src, df, bars=bars)
            if not ev["ok"]:
                if idx == 0:
                    return None, [], {"symbol": sym, "reason": "公式错误", "errors": ev["errors"][:3]}
                groups.append({"id": ind["id"], "name": ind["name"], "error": True})
                continue
            summ = summarize_signals(ev["signals"], ev["bars"])
            groups.append({
                "id": ind["id"], "name": ind["name"], "kind": ind["kind"],
                "error": False, **summ,
            })
            if sink is not None:
                events.extend(signal_events(ev["signals"], sym, nm, ind))

        main_g = groups[0]
        row = {
            "symbol": sym, "name": nm,
            "kind": instrument_kind(sym, nm),
            "sector": sector_of(sym, stock_map),
            "bars": bars,
            "latest_close": scan["current_price"],
            "latest_date": str(df["date"].iloc[-1])[:10],
            **scan,
            # 主指标字段保持顶层（兼容既有渲染与排序）
            **{k: v for k, v in main_g.items() if k not in ("id", "name", "kind", "error")},
            "groups": groups,
        }
        return row, events, None

    workers = 8 if bulk else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, s): s for s in syms}
        for f in concurrent.futures.as_completed(futs):
            sym = futs[f]
            done += 1
            try:
                row, evts, err = f.result()
            except FileNotFoundError:
                row, evts, err = None, [], {"symbol": sym, "reason": "无本地数据"}
            except Exception as e:
                row, evts, err = None, [], {"symbol": sym, "reason": str(e)[:100]}
            if sink is not None and evts:
                with _lock:
                    bucket = sink.setdefault("events", [])
                    if len(bucket) < 500000:
                        bucket.extend(evts)
            if err:
                errors.append(err)
            else:
                results.append(row)
            now = time.time()
            if now - last_emit >= 0.08 or done == total:
                last_emit = now
                yield {
                    "event": "progress", "stage": "run", "done": done, "total": total,
                    "symbol": sym, "name": names.get(sym, sym),
                    "kind": instrument_kind(sym, names.get(sym, sym)),
                    "sector": sector_of(sym, stock_map), "ok": err is None,
                }

    # 默认做多优先：底背离排前（同档内按适宜度）
    results.sort(key=long_priority)
    primary = None
    if results:
        top = results[0]
        try:
            df = _trial_df(data_dir, top["symbol"], tf, snapshot, quotes, live)
            panels = []
            for idx, ind in enumerate(all_inds):
                use_src = src if idx == 0 else ind["source"]
                ev = evaluate_formula(use_src, df, bars=bars)
                if not ev["ok"]:
                    continue
                panels.append({
                    "id": ind["id"], "name": ind["name"], "kind": ind["kind"],
                    "series": ev["series"], "signals": ev["signals"],
                    "reference_lines": ev["reference_lines"],
                })
            primary = {
                "symbol": top["symbol"], "name": top["name"], "tf": tf,
                "kline": kline_payload(df, bars=bars),
                "panels": panels,
                # 兼容字段：第一个面板作为主面板
                "series": panels[0]["series"] if panels else [],
                "signals": panels[0]["signals"] if panels else [],
                "reference_lines": panels[0]["reference_lines"] if panels else [],
            }
        except Exception:
            pass

    def _sum(gk):
        return sum(g.get(gk, 0) for r in results for g in r.get("groups", []))

    n_res = len(results)
    yield {"event": "done", "result": {
        "ok": True, "indicator": indicator["id"], "kind": kind,
        "indicators": [{"id": i["id"], "name": i["name"], "kind": i["kind"]} for i in all_inds],
        "requested": len(syms), "tested": n_res, "failed": len(errors),
        "total_buy": _sum("n_buy"), "total_sell": _sum("n_sell"),
        "total_bottom_div": _sum("n_bottom_div"), "total_top_div": _sum("n_top_div"),
        "n_up": sum(1 for r in results if r.get("trend_label") == "上涨"),
        "n_down": sum(1 for r in results if r.get("trend_label") == "下跌"),
        "avg_long_score": round(sum(r.get("long_score") or 0 for r in results) / n_res, 2) if n_res else None,
        "n_latest_signal": sum(1 for r in results if r.get("last_bar_signals")),
        "n_latest_bottom_div": sum(1 for r in results if "底背离" in (r.get("last_bar_signals") or [])),
        "primary": primary, "results": results, "errors": errors[:50],
    }}


def run_trial(data_dir: str, indicator: dict, symbols: list[str], tf: str = "D1",
              bars: int = 730, source: str | None = None, params: dict | None = None,
              max_symbols: int = 10000, live: bool = True,
              on_progress: Callable[[dict], None] | None = None,
              want_primary: bool = True, scope: dict | None = None,
              extra_indicators: list[dict] | None = None,
              sink: dict | None = None) -> dict:
    """同步版试跑：复用 iter_trial，on_progress 逐只回调。"""
    out = None
    for ev in iter_trial(data_dir, indicator, symbols, tf=tf, bars=bars,
                         source=source, params=params, max_symbols=max_symbols,
                         live=live, scope=scope, extra_indicators=extra_indicators,
                         sink=sink):
        if ev["event"] == "progress" and on_progress:
            on_progress(ev)
        elif ev["event"] == "done":
            out = ev["result"]
    return out or {}
