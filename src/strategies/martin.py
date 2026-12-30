# -*- coding: utf-8 -*-
"""
Martin（Martin Luk）交易策略 —— 完整规则化实现。

来源：视频字幕《23岁的香港交易员 Martin 有点强》。
策略本质：只挑"止损能放到很近"的机会，用极窄止损 + 大 R 倍数获利；
赚一笔够亏多笔，靠高盈亏比和容错率取胜。

核心规则（字幕逐条对应）
------------------------
1. 只用三样指标：EMA(9/21/50/150)、AVWAP、成交额；另盯 ADR。
2. 三种买法：
   a) 回调(Pullback)：趋势向上 + 位置要早 + 回调到支撑(9EMA/AVWAP/前高低/缺口叠加)，
      分钟图 V 型反转、涨过前一根 K 线高点买入。
   b) 突破(Breakout)：整理 1~2 周 + K线贴 9EMA + Inside Day + 股价在 AVWAP 上，
      一过前一日最高点就买（不等整理区上沿）。
   c) EP 跳空(Earnings Play)：财报跳空高开(≥10% + 巨量)，
      现在多等"先砸破开盘区间低点再涨回"，5/15 分钟长过前一根高点才买。
3. 止损：先定好、从不破例。优先当日最低点；太远则用触发K线最低点/前一根最低点；
   宽度上限 = ADR 的一半、且 ≤5%；>3% 一般不做。
4. 仓位：单笔风险 ≈ 账户 0.5%，倒算 = (账户×0.5%)/(入场-止损)；
   多数 25%~30%，小盘 20% 或更低；连亏下调、连盈上调。
5. 卖出：≥3~5R 且离均线远才卖第一批(约15%)，顺势拿更久；
   涨 2~3 天后 9EMA 升到买入价上→止损移到成本；
   余仓用 9EMA 跟踪，收盘跌破全卖（美股盘对应挂 9EMA 下方止损单）；
   高于 9EMA 15%~20% 再卖一些、放巨量也卖一些；看大盘决定卖多卖少。
6. 少做/不做（环境过滤）：①自己的单子连亏→减仓/停一两天；
   ②指数(QQQ/IWM)回到向上的 9/21EMA 才适合出手，连涨几周不回调不再开新仓；
   ③观察名单强(50>150)转弱的股票变多→行情变差。

数据现实与处理方式
------------------
本项目主要是 A股/ETF 日线，缺少：分钟线、市值、板块、盘前行情、财报日历。
因此：
  - 三种买法用**日线代理条件**判定，输出的是"日线级别的准备状态 + 参考入场/止损"，
    精确买点（V型反转、开盘区间高点）需在次日分钟图确认，已在 notes 明确提示；
  - EP 跳空用"当日跳空幅度 + 放量"代理，无法知道是否有财报，需人工核对消息；
  - 市值/板块/QQQ/IWM 无法判定时 regime 里标注 unavailable，不臆造。
  - A股无盘前、T+1，买卖时点与美股不同，caveats 里说明。

本模块**不构成投资建议**，仅用于技术研究。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .base import Condition, Entry, Strategy, StrategyResult
from . import indicators as ind


MIN_BARS = 60
DEFAULT_ACCOUNT = 10000.0      # 演示账户（美元/人民币均为比例计算，不影响百分比）
DEFAULT_RISK = 0.005           # 单笔风险 0.5%
MAX_STOP_PCT = 5.0             # 止损宽度硬上限 5% (ADR一半, 且最多5%)
PREFERRED_STOP_PCT = 3.0       # 超过 3% 一般不做
AVWAP_WINDOW = 60


_SIGNAL_LABEL = {
    "ready": "可入场", "watch": "观察中", "wait": "等待", "skip": "不适合",
}
_METHOD_LABEL = {
    "pullback": "回调反转", "breakout": "突破", "ep_gap": "财报跳空",
}


def _f(x, default=float("nan")) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _r(x, n=4) -> float | None:
    v = _f(x, float("nan"))
    return None if math.isnan(v) else round(v, n)


def _pct(a, b) -> float | None:
    """(b-a)/a*100，带方向（用于涨跌、距离现价）"""
    if a is None or b is None:
        return None
    a, b = _f(a, float("nan")), _f(b, float("nan"))
    if math.isnan(a) or math.isnan(b) or a <= 0:
        return None
    return (b - a) / a * 100.0


def _dist(a, b) -> float | None:
    """|b-a|/a*100，无方向（用于入场到止损的距离，恒为正）"""
    p = _pct(a, b)
    return None if p is None else abs(p)


def _build_entry(method: str, conditions: list[Condition], *,
                 entry: float | None, stop: float | None, stop_basis: str,
                 adr: float, risk: float, account: float, notes: list[str],
                 max_position_pct: float = 30.0, target_r: float = 3.0) -> Entry:
    """按统一规则计算止损宽度、R、仓位，生成一个买点计划。"""
    hard_ok = all(c.ok is True for c in conditions if c.required)
    unknown = any(c.ok is None for c in conditions if c.required)
    stop_pct = _dist(entry, stop)
    # 止损越宽风险越大：超过上限直接跳过；超过 3% 降级为观察
    too_wide = stop_pct is not None and stop_pct > MAX_STOP_PCT
    wide = stop_pct is not None and stop_pct > PREFERRED_STOP_PCT

    if too_wide:
        status = "skip"
    elif hard_ok and not unknown:
        status = "watch" if wide else "ready"
    elif hard_ok and unknown:
        status = "watch"
    else:
        status = "wait"

    position_pct = None
    target_price = None
    r_mult = None
    if status in ("ready", "watch") and entry and stop and stop_pct and stop_pct > 0:
        # 仓位倒算：(账户 × 单笔风险) / 止损距离% -> 名义金额 -> 占账户比
        amount = account * risk / (stop_pct / 100.0)
        raw_pct = amount / account * 100.0
        position_pct = min(raw_pct, max_position_pct)
        # A股按 100 股一手取整的约束在界面提示，不在此强行取整
        target_price = entry * (1 + target_r * stop_pct / 100.0)
        r_mult = target_r
        if raw_pct > max_position_pct:
            notes = notes + [f"按0.5%风险倒算需 {raw_pct:.0f}% 仓位，超过 Martin 常见的 {max_position_pct:.0f}% 上限，已封顶（实际单笔风险随之降低）"]

    if too_wide:
        notes = notes + [f"止损宽度 {stop_pct:.2f}% 超过 {MAX_STOP_PCT}% 上限，按 Martin 规则放弃该买点"]
    elif wide:
        notes = notes + [f"止损宽度 {stop_pct:.2f}% 超过 {PREFERRED_STOP_PCT}% 偏好值，Martin 通常等更近的买点"]

    return Entry(
        method=method,
        method_label=_METHOD_LABEL[method],
        signal=status,
        signal_label=_SIGNAL_LABEL[status],
        entry_price=_r(entry),
        stop_price=_r(stop),
        stop_pct=_r(stop_pct, 2),
        stop_basis=stop_basis,
        r_multiple=r_mult,
        target_price=_r(target_price),
        position_pct=_r(position_pct, 2),
        risk_per_trade=round(risk * 100, 3),
        conditions=conditions,
        notes=notes,
    )


class MartinStrategy(Strategy):
    key = "martin"
    title = "Martin 窄止损高 R 策略"
    description = "回调 / 突破 / 财报跳空三种买法，窄止损 + 大盈亏比 + 0.5% 固定风险仓位"

    def analyze(self, df: pd.DataFrame, symbol: str, tf: str = "D1",
                account: float = DEFAULT_ACCOUNT, risk: float = DEFAULT_RISK,
                market_trend: str | None = None, **params) -> StrategyResult:
        """
        参数：
            account        演示账户金额（仅用于仓位比例换算）
            risk           单笔风险比例，默认 0.005 (0.5%)
            market_trend   大盘环境覆盖值：'up'/'down'/'flat'；None 则尝试用标的自身代理
        """
        if df is None or len(df) < MIN_BARS:
            raise ValueError(f"数据不足：需要至少 {MIN_BARS} 根K线，当前 {0 if df is None else len(df)} 根")

        df = df.copy().sort_values("date").reset_index(drop=True)
        cur = df.iloc[-1]
        price = _f(cur["close"])
        date = str(cur["date"])

        # ---------- 指标 ----------
        e9, e21, e50, e150 = (ind.ema(df["close"], p) for p in (9, 21, 50, 150))
        e9v, e21v, e50v, e150v = (_f(s.iloc[-1]) for s in (e9, e21, e50, e150))
        a = ind.adr(df, 20)
        half_adr = a / 2.0 if math.isfinite(a) else float("nan")
        anchor_idx, anchor_basis = ind.choose_avwap_anchor(df, AVWAP_WINDOW)
        avwap = ind.avwap(df, anchor_idx)
        avwap_v = _f(avwap.iloc[-1], float("nan"))
        stack = ind.ema_stack(e9v, e21v, e50v)
        cons = ind.consolidation(df, lookback=15)
        gaps = ind.unfilled_gap(df, lookback=60)
        swings = ind.swing_levels(df, window=5, count=5)
        inside = ind.inside_day(df)

        # 近期高点（用于突破买法：过前一日高点即买）
        prev_high = _f(df["high"].iloc[-2])
        prev_low = _f(df["low"].iloc[-2])
        day_low = _f(cur["low"])
        day_high = _f(cur["high"])
        prev_close = _f(df["close"].iloc[-2])
        gap_pct = _pct(prev_close, _f(cur["open"]))  # 开盘跳空幅度
        vol20 = _f(df["volume"].tail(20).mean())
        vol_today = _f(cur["volume"])
        vol_ratio = vol_today / vol20 if vol20 and vol20 > 0 else float("nan")

        e9_prev = _f(e9.iloc[-2])
        e21_prev = _f(e21.iloc[-2])
        e9_rising = ind.rising(e9, 5)
        e21_rising = ind.rising(e21, 5)

        # ---------- 环境过滤（regime） ----------
        regime_checks = []
        # 1) 自己的"模拟连亏"：统计最近 8 根里，收盘跌破当日 9EMA 的次数作为逆风代理
        recent = df.tail(8)
        breaks = int((recent["close"].astype(float).values < e9.reindex(recent.index).values).sum())
        opp = breaks >= 4
        regime_checks.append({"name": "自身动能", "ok": not opp,
                              "detail": f"近8根有 {breaks} 根收在9EMA下方" + ("（逆风，Martin 会减仓/暂停）" if opp else "")})
        # 2) 指数/大盘：外部传入优先；否则用标的自身均线方向做弱代理
        if market_trend in ("up", "down", "flat"):
            mkt_ok = market_trend == "up"
            mkt_src = "外部传入"
            mkt_detail = f"大盘={market_trend}"
        else:
            mkt_ok = bool(stack["bull_stack"] and e9_rising)
            mkt_src = "标的自身代理（缺少 QQQ/IWM 数据）"
            mkt_detail = "多头排列且9EMA上行" if mkt_ok else "均线未形成多头/未上行"
        regime_checks.append({"name": "大盘环境", "ok": mkt_ok, "detail": mkt_detail, "source": mkt_src})
        # 3) 连涨几周不回调 → 不开新仓
        run = 0
        for i in range(len(df) - 1, 0, -1):
            if _f(df["close"].iloc[i]) > _f(df["close"].iloc[i - 1]):
                run += 1
            else:
                break
        extended = run >= 12
        regime_checks.append({"name": "连续上涨", "ok": not extended,
                              "detail": f"连续 {run} 根上涨" + ("（连涨太久，Martin 不再大量开新仓）" if extended else "")})
        regime_ok = all(c["ok"] for c in regime_checks)

        # ---------- 支撑叠加 ----------
        support_levels = []
        for name, val in (("EMA9", e9v), ("EMA21", e21v), ("EMA50", e50v),
                          ("AVWAP", avwap_v)):
            if not math.isnan(val):
                support_levels.append({"name": name, "price": _r(val),
                                       "dist_pct": _r(_pct(price, val), 2)})
        for g in gaps:
            support_levels.append({"name": f"缺口({g['type']})", "price": g["high"] if g["type"] == "up" else g["low"],
                                   "dist_pct": _r(_pct(price, g["high"] if g["type"] == "up" else g["low"]), 2)})
        for lv in swings["lows"][-3:]:
            support_levels.append({"name": "前低", "price": lv["price"], "dist_pct": _r(_pct(price, lv["price"]), 2)})
        # 现价下方的支撑，按距现价由近到远
        below = sorted([s for s in support_levels if s["dist_pct"] is not None and s["dist_pct"] <= 0],
                       key=lambda x: abs(x["dist_pct"] or 0))

        # ================= 买法 1：回调 =================
        pull_conditions = [
            Condition("均线多头排列(9>21>50)", stack["bull_stack"] or (stack["e9_gt_e21"] and stack["e21_gt_e50"]),
                      f"EMA9={_r(e9v)} EMA21={_r(e21v)} EMA50={_r(e50v)}"),
            Condition("均线向上", e9_rising and e21_rising,
                      f"9EMA{'↑' if e9_rising else '↓'} 21EMA{'↑' if e21_rising else '↓'}"),
            Condition("回调到位(触及9EMA/AVWAP附近)",
                      (not math.isnan(e9v) and price <= e9v * 1.03) or
                      (not math.isnan(avwap_v) and price <= avwap_v * 1.03),
                      f"现价{_r(price)} vs 9EMA{_r(e9v)} / AVWAP{_r(avwap_v)}"),
            Condition("位置要早(非连涨远离均线)", not extended,
                      "连涨克制" if not extended else "连涨过久，避开"),
            Condition("止损失窄(<=3%偏好)", None if math.isnan(half_adr) else half_adr <= PREFERRED_STOP_PCT,
                      f"ADR {_r(a,2)}% → 半幅 {_r(half_adr,2)}%", required=False),
        ]
        # 回调买点：以当日低点或触发K线低点为止损
        stop1 = day_low if (_dist(price, day_low) or 99) <= MAX_STOP_PCT else min(day_low, prev_low)
        pull = _build_entry(
            "pullback", pull_conditions,
            entry=price, stop=stop1 if (_dist(price, stop1) or 0) > 0 else price * 0.98,
            stop_basis="当日最低点（太远则用触发K线/前一根低点）",
            adr=a, risk=risk, account=account,
            notes=["精确买点：次日分钟图等急跌触支撑后 V 型反转，涨过前一根K线高点即买",
                   "支撑叠加最佳：均线 + AVWAP + 前高前低 + 未补缺口 落在同一价位"],
        )

        # ================= 买法 2：突破 =================
        brk_conditions = [
            Condition("整理充分(1~2周波动收窄)", cons["is_consolidation"],
                      f"近15根振幅 {_r(cons['recent_range_pct'],2)}% vs 前15根 {_r(cons['prior_range_pct'],2)}%"),
            Condition("K线贴近9EMA", not math.isnan(e9v) and abs(price - e9v) / price <= 0.03,
                      f"现价距9EMA {_r(_pct(e9v, price),2)}%"),
            Condition("股价在AVWAP上方", (not math.isnan(avwap_v)) and price > avwap_v,
                      f"现价{_r(price)} vs AVWAP{_r(avwap_v)}"),
            Condition("Inside Day 或 逼近前高", inside or price >= prev_high * 0.98,
                      ("是 Inside Day" if inside else f"现价距前高 {_r(_pct(prev_high, price),2)}%")),
            Condition("止损失窄(<=3%偏好)", None if math.isnan(half_adr) else half_adr <= PREFERRED_STOP_PCT,
                      f"半 ADR {_r(half_adr,2)}%", required=False),
        ]
        # 突破买点：过前一日最高点即买（不等整理区上沿）
        stop2 = day_low if (_dist(prev_high, day_low) or 99) <= MAX_STOP_PCT else prev_low
        brk = _build_entry(
            "breakout", brk_conditions,
            entry=prev_high, stop=stop2 if (_dist(prev_high, stop2) or 0) > 0 else prev_high * 0.97,
            stop_basis="当日最低点（Martin：在前高买、止损放当日低点就近得多）",
            adr=a, risk=risk, account=account,
            notes=["买点：股价一过前一日最高点就买，不等冲过整理区上沿",
                   "周线长期横盘后的第一次突破最受欢迎（需更大周期确认）"],
        )

        # ================= 买法 3：财报跳空 EP =================
        gap_ok = gap_pct is not None and gap_pct >= 10.0
        vol_ok = (not math.isnan(vol_ratio)) and vol_ratio >= 2.0
        ep_conditions = [
            Condition("跳空高开>=10%", gap_ok,
                      f"开盘跳空 {_r(gap_pct,2)}%（Kula 标准 10% 以上）"),
            Condition("放量(量>=20日均量2倍)", vol_ok,
                      f"今日量/20日均量 = {_r(vol_ratio,2)}"),
            Condition("回补后转强(收盘>开盘)", price > _f(cur["open"]),
                      f"收盘{_r(price)} vs 开盘{_r(_f(cur['open']))}"),
            Condition("止损失窄(<=3%偏好)", None if math.isnan(half_adr) else half_adr <= PREFERRED_STOP_PCT,
                      f"半 ADR {_r(half_adr,2)}%", required=False),
        ]
        stop3 = min(day_low, prev_low)
        ep = _build_entry(
            "ep_gap", ep_conditions,
            entry=price, stop=stop3 if (_dist(price, stop3) or 0) > 0 else price * 0.975,
            stop_basis="触发突破K线最低点（当日最低太远时）",
            adr=a, risk=risk, account=account,
            notes=["当前数据无法识别财报事件，跳空需人工核对是否有消息",
                   "Martin 现在多等：先跌破开盘区间低点再涨回、5/15分钟长过前一根高点才买"],
        )

        # ---------- 选股扫描器 ----------
        screening = {
            "strong_stock_filter": {
                "market_cap_100m_usd": None,
                "turnover_50m_usd": None,
                "weekly_vol_3_5pct": _f(df["close"].pct_change().tail(5).std() * 100 * math.sqrt(5)) >= 3.5,
                "above_21ema": price > e21v,
                "note": "市值/成交额门槛缺少美元口径数据，未判定；波动率与21EMA已按日线代理判定",
            },
            "premarket_gap_filter": {
                "adr_above_5pct": (not math.isnan(a)) and a >= 5.0,
                "turnover_100m_usd": None,
                "adr": _r(a, 2),
                "note": "盘前跳空与美元成交额需外部数据",
            },
            "float_market": "A股 T+1、无盘前盘后，与美股原版时点不同（见 caveats）",
        }

        # ---------- 卖出计划 ----------
        first_batch_price = None
        if not math.isnan(e9v) and e9v > 0:
            first_batch_price = e9v * 1.15  # "股价比日线9EMA高出15%~20%再卖一些"
        exit_plan = {
            "first_target_r": "3~5R（顺势可到15R+）",
            "first_batch_pct": 15,
            "first_batch_trigger": "涨到3~5R且1小时图离均线远，或价格高于9EMA 15%~20%",
            "first_batch_price_hint": _r(first_batch_price),
            "breakeven_rule": "涨2~3天后9EMA升到买入价上方，止损移至成本价",
            "trailing_rule": "余仓用日线9EMA跟踪；收盘跌破9EMA全卖（美股因时差改挂9EMA下方止损单）",
            "volume_rule": "大涨后突然放巨量，卖一部分",
            "market_dependent": "大盘刚反弹多卖、走稳后少卖多拿；连涨数月则多卖甚至清仓",
            "partial_note": "分批卖出，每次约15%，不一次全卖（除非大盘高位）",
        }

        caveats = [
            "策略来源为视频字幕，仅作技术研究，不构成投资建议。",
            "本项目以日线为主：V型反转、开盘区间高点等分钟级买点需在次日分钟图人工确认。",
            "缺少市值、板块、盘前行情、财报日历与 QQQ/IWM 指数数据，相关过滤未判定或用代理值。",
            "A股 T+1、涨跌停、无盘前盘后，与美股原版执行时点不同；仓位金额仅为比例演示。",
            "历史业绩（969% 等）为视频披露口径，未经独立验证，不代表未来表现。",
        ]

        return StrategyResult(
            symbol=symbol, name=symbol, tf=tf, price=_r(price), date=date,
            regime={"ok": regime_ok, "checks": regime_checks,
                    "summary": "适合出手" if regime_ok else "环境逆风，Martin 会减仓或暂停"},
            entries=[pull, brk, ep],
            exit_plan=exit_plan,
            screening=screening,
            indicators={
                "ema9": _r(e9v), "ema21": _r(e21v), "ema50": _r(e50v), "ema150": _r(e150v),
                "avwap": _r(avwap_v), "avwap_anchor": anchor_idx, "avwap_anchor_basis": anchor_basis,
                "adr_pct": _r(a, 2), "half_adr_pct": _r(half_adr, 2),
                "atr": _r(ind.atr(df)),
                "inside_day": inside,
                "gap_pct": _r(gap_pct, 2), "volume_ratio": _r(vol_ratio, 2),
                "unfilled_gaps": gaps[:4],
                "support_stack": below[:6],
            },
            caveats=caveats,
        )
