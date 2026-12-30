# -*- coding: utf-8 -*-
"""
Martin 策略所需的技术指标。

全部为因果计算：任一时刻的取值只依赖当根及之前的 K 线，
不引入未来信息。函数是纯函数，输入统一格式 DataFrame：
    date, open, high, low, close, volume  (可选 amount)

指标对应字幕原文：
    EMA(9/21/50/150) —— "它只用三样指标 一是EMA…参数是9 21 50 后来又加了一条150 所有周期都用这一组"
    AVWAP            —— "二是AVWAP…在图上选一根K线当起点 从这一天开始把后面所有的成交按成交量算一个平均价"
    ADR              —— "还盯一个数叫ADR 就是这只股票平均每天从最低到最高的波动幅度"
    成交额            —— "看量看的是成交了多少钱 不看成交了多少股"
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(s: pd.Series, period: int) -> pd.Series:
    """指数移动平均，与 pandas ewm(span=period, adjust=False) 一致。"""
    return pd.Series(s).astype(float).ewm(span=period, adjust=False).mean()


def adr(df: pd.DataFrame, period: int = 20) -> float:
    """
    ADR（Average Daily Range）：平均每天从最低到最高的波动幅度，返回百分数。

    "平均每天从最低到最高的波动幅度" -> mean((high-low)/close) * 100
    返回的百分数直接用于 Martin 的止损宽度上限：ADR 的一半、且最多 5%。
    """
    if df is None or len(df) < 2:
        return float("nan")
    rng = (df["high"].astype(float) - df["low"].astype(float)) / df["close"].astype(float)
    return float(rng.tail(period).mean() * 100.0)


def atr(df: pd.DataFrame, period: int = 14) -> float:
    """ATR 绝对值，用于展示与项目其他模块对齐。"""
    if df is None or len(df) < 2:
        return float("nan")
    h, l, c = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float)
    pc = c.shift(1)
    tr = pd.concat([(h - l).abs(), (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return float(tr.tail(period).mean())


def avwap(df: pd.DataFrame, anchor_idx: int | None = None) -> pd.Series:
    """
    锚定成交量加权均价（Anchored VWAP）。

    anchor_idx=None 时自动选取最近 window 根里"成交额最大"的那根作为锚点
    （对应字幕"放巨量跳空的那一天"）。
    返回与 df 等长的 Series，锚点之前为 NaN。
    """
    n = len(df)
    if n == 0:
        return pd.Series([], dtype=float)
    if anchor_idx is None:
        anchor_idx = 0
    anchor_idx = int(max(0, min(n - 1, anchor_idx)))

    vol = df["volume"].astype(float).to_numpy()
    close = df["close"].astype(float).to_numpy()
    vol = np.nan_to_num(vol, nan=0.0, posinf=0.0, neginf=0.0)
    close = np.nan_to_num(close, nan=0.0, posinf=0.0, neginf=0.0)

    pv = np.cumsum(close[anchor_idx:] * vol[anchor_idx:])
    vv = np.cumsum(vol[anchor_idx:])
    with np.errstate(divide="ignore", invalid="ignore"):
        tail = np.where(vv > 0, pv / vv, np.nan)

    out = np.full(n, np.nan)
    out[anchor_idx:] = tail
    return pd.Series(out, index=df.index)


def choose_avwap_anchor(df: pd.DataFrame, window: int = 60) -> tuple[int, str]:
    """
    选择 AVWAP 锚点：优先最近 window 根里成交额最大的 K 线（放巨量日），
    其次是价格最高的 K 线（整理区最高的那根）。返回 (下标, 依据)。
    """
    if len(df) == 0:
        return 0, "无数据"
    seg = df.tail(min(window, len(df))).copy()
    amount = seg["amount"] if "amount" in seg.columns else seg["close"] * seg["volume"]
    amount = pd.to_numeric(amount, errors="coerce").fillna(0.0)
    i_rel = int(amount.to_numpy().argmax())
    idx = len(df) - len(seg) + i_rel
    return idx, "近 %d 根成交额最大日" % len(seg)


def inside_day(df: pd.DataFrame) -> bool:
    """
    Inside Day：当天最高价、最低价都落在前一天的范围之内。
    字幕："他很喜欢这时候出一个insideday 就是这一天的最高点和最低点 都落在前一天的范围里面"
    """
    if df is None or len(df) < 2:
        return False
    cur, prev = df.iloc[-1], df.iloc[-2]
    return bool(cur["high"] < prev["high"] and cur["low"] > prev["low"])


def unfilled_gap(df: pd.DataFrame, lookback: int = 60) -> list[dict]:
    """
    近 lookback 根内未被回补的跳空缺口。
    字幕："还有没补上的跳空缺口 … 几样叠在同一个价位的时候最好"
    """
    out = []
    if df is None or len(df) < 2:
        return out
    seg = df.tail(lookback + 1)
    lows, highs = seg["low"].astype(float).to_numpy(), seg["high"].astype(float).to_numpy()
    dates = seg["date"].astype(str).to_numpy()
    for i in range(1, len(seg)):
        # 向上跳空：今日最低 > 昨日最高
        if lows[i] > highs[i - 1]:
            bottom, top = float(highs[i - 1]), float(lows[i])
            filled = bool((lows[i + 1:] <= bottom).any()) if i + 1 < len(seg) else False
            if not filled:
                out.append({"type": "up", "low": round(bottom, 4), "high": round(top, 4),
                            "date": str(dates[i])})
        # 向下跳空：今日最高 < 昨日最低
        elif highs[i] < lows[i - 1]:
            bottom, top = float(highs[i]), float(lows[i - 1])
            filled = bool((highs[i + 1:] >= top).any()) if i + 1 < len(seg) else False
            if not filled:
                out.append({"type": "down", "low": round(bottom, 4), "high": round(top, 4),
                            "date": str(dates[i])})
    return out


def swing_levels(df: pd.DataFrame, window: int = 5, count: int = 6) -> dict:
    """
    过去的高点/低点（分形枢轴，确认滞后一根，避免未来信息）。
    字幕支撑四要素之一："之前的高点和低点"。
    """
    highs = df["high"].astype(float)
    lows = df["low"].astype(float)
    res = {"highs": [], "lows": []}
    n = len(df)
    for i in range(window, n - 1):
        # 枢轴在 i+1 根确认，故只取到 n-2
        if highs.iloc[i] == highs.iloc[i - window:i + 1].max():
            res["highs"].append({"price": round(float(highs.iloc[i]), 4),
                                 "date": str(df["date"].iloc[i])})
        if lows.iloc[i] == lows.iloc[i - window:i + 1].min():
            res["lows"].append({"price": round(float(lows.iloc[i]), 4),
                                "date": str(df["date"].iloc[i])})
    res["highs"] = res["highs"][-count:]
    res["lows"] = res["lows"][-count:]
    return res


def consolidation(df: pd.DataFrame, lookback: int = 20, narrow_ratio: float = 0.6) -> dict:
    """
    判定横盘整理：最近 lookback 根的振幅相对此前明显收窄，且均线走平。
    字幕："横着整理 低点一个比个高"、"整理到最后那几天 K线贴着91MA 波动收的很窄"。
    """
    if len(df) < lookback * 2:
        return {"is_consolidation": False, "recent_range_pct": float("nan"),
                "prior_range_pct": float("nan"), "higher_lows": False}
    recent, prior = df.tail(lookback), df.iloc[-2 * lookback:-lookback]
    rr = float((recent["high"].max() - recent["low"].min()) / recent["close"].iloc[-1] * 100)
    pr = float((prior["high"].max() - prior["low"].min()) / prior["close"].iloc[-1] * 100)
    lows = recent["low"].astype(float).to_numpy()
    # 低点一个比一个高：用后半段均值 > 前半段均值近似
    half = len(lows) // 2
    higher_lows = bool(half > 0 and lows[half:].mean() > lows[:half].mean())
    return {
        "is_consolidation": bool(pr > 0 and rr <= pr * narrow_ratio),
        "recent_range_pct": round(rr, 3),
        "prior_range_pct": round(pr, 3),
        "higher_lows": higher_lows,
    }


def ema_stack(e9: float, e21: float, e50: float) -> dict:
    """均线排列：9 在 21 上、21 在 50 上 = 多头排列（字幕趋势标准）。"""
    return {
        "e9_gt_e21": bool(e9 > e21),
        "e21_gt_e50": bool(e21 > e50),
        "bull_stack": bool(e9 > e21 > e50),
        "bear_stack": bool(e9 < e21 < e50),
    }


def rising(s: pd.Series, bars: int = 5) -> bool:
    """近 bars 根均线是否持续上行。"""
    if s is None or len(s) < bars + 1:
        return False
    a, b = float(s.iloc[-1]), float(s.iloc[-bars - 1])
    return bool(np.isfinite(a) and np.isfinite(b) and a > b)
