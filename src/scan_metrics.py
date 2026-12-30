"""全品种扫描指标：主页「全品种矩阵」与指标工作台「试跑结果」共用同一份口径。

所有字段都与 app.py 原 compute_analyze_all 完全一致，避免两处界面出现不同数值。

距离带兜底说明
--------------
SREngine 只输出 0.5~5.0 ATR 距离带内的关键位（与走查回测口径一致）。
强趋势/刚上市/贴着支撑运行的品种，带内可能没有同侧关键位，导致主页出现
「触及概率 / 守住概率 / 距离 / 最近支撑」整排 "—"。
为了让全品种汇总每一列都有可比数值，这里在严格带内为空时额外计算一个
「带外参考位」（放宽到 0.02~25 ATR，仍无则取近期极点），并用同一套双概率
模型给出参考概率，同时用 nearest_fallback=True 明确标注口径，避免与严格带内
结果混淆。单品种详情图仍只绘制严格带内的关键位。
"""
import json
import math
import os
from types import SimpleNamespace

from src.sr_engine import SREngine, build_summary, get_calibration, get_prob_models

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NAMES_FILE = os.path.join(_PROJECT_ROOT, "data", "stock_names.json")
_names_cache = {"mtime": None, "data": {}}
_engine = SREngine(n_zones=6)


def load_stock_names() -> dict:
    try:
        mtime = os.path.getmtime(_NAMES_FILE)
    except OSError:
        return _names_cache["data"]
    if _names_cache["mtime"] != mtime:
        try:
            with open(_NAMES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            _names_cache["data"] = data if isinstance(data, dict) else {}
            _names_cache["mtime"] = mtime
        except (OSError, ValueError):
            pass
    return _names_cache["data"]


def trend_rank(label: str) -> int:
    if label == "上涨":
        return 2
    if label in ("震荡", "盘整", "横盘"):
        return 1
    return 0


def long_score(r: dict) -> float:
    """做多适宜度综合分（仅用于排序，不是收益预测）。

    权重刻意让趋势占主导：A 股不能做空，所以上涨趋势的品种整体排在前面；
    同趋势内再按有效概率、守住概率、是否贴近支撑、当日强弱细分。
    """
    trend = trend_rank(r.get("trend_label") or "")
    p_eff = r.get("p_effective") or 0.0
    p_hold = r.get("p_hold") or 0.0
    dist = r.get("nearest_distance_pct")
    near_support = 1 if (dist is not None and -0.5 <= dist <= 4.0) else 0
    chg = max(-10.0, min(10.0, r.get("change_pct") or 0.0))
    return round(1000 * trend + 100 * p_eff + 25 * p_hold * near_support + chg, 2)


def _relaxed_nearest(df, symbol: str, direction: str, internal: dict) -> dict | None:
    """严格距离带内无同侧关键位时，生成带外参考位（含双概率）。

    概率模型特征里的距离夹到 [0.15, 6.0] ATR，避免带外距离导致外推失真；
    展示的距离与价位仍为真实值，并通过 nearest_fallback 标记。
    """
    close = df["close"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    price = float(close[-1])
    if not (price > 0):
        return None

    atr = None
    ctx = internal.get("ctx")
    raw = list(internal.get("raw_levels") or [])
    if ctx is not None and len(df) >= 15:
        try:
            atr = max(float(ctx.atr), 1e-12)
        except Exception:
            ctx = None
    if atr is None or not math.isfinite(atr):
        # 上市不足 15 根：用最近价格 3% 作为 ATR 近似，仅用于兜底展示
        atr = max(price * 0.03, 1e-6)

    kind = "support" if direction == "long" else "resistance" if direction == "short" else "support"
    if not raw and ctx is not None:
        try:
            raw = list(_engine.det.detect(ctx))
        except Exception:
            raw = []

    cands = []
    for z in raw:
        if z.kind != kind:
            continue
        if (kind == "support" and z.high >= price) or (kind == "resistance" and z.low <= price):
            continue
        d = abs(z.center - price) / atr
        if d < 0.02 or d > 25.0:
            continue
        cands.append(z)

    if cands:
        z = min(cands, key=lambda x: abs(x.dist_atr))
        true_dist_atr = float(z.dist_atr)
        true_dist_pct = float(z.dist_pct)
        width_atr = max(0.15, min(float(z.width_atr), 2.0))
        center = float(z.center)
        half_w = max(width_atr * atr / 2.0, center * 0.001)
        low_, high_ = (center - half_w, center + half_w) if kind == "support" else (center - half_w, center + half_w)
        meta = dict(z.meta or {})
        score = float(z.score)
    else:
        # 完全没有枢轴级关键位：取最近 N 根的最低/最高价作为参考位
        n = min(60, len(df))
        center = float(low[-n:].min()) if kind == "support" else float(high[-n:].max())
        half_w = max(atr * 0.25, center * 0.002)
        low_, high_ = center - half_w, center + half_w
        true_dist_atr = (center - price) / atr
        true_dist_pct = (center / price - 1.0) * 100.0
        width_atr = (high_ - low_) / atr
        meta = {"n_events": 1, "stale": 0.85, "p_stall": 0.5, "vp": 0.5, "close": 0.5}
        score = 0.0

    # 模型特征距离夹逼到训练分布附近，防止带外距离外推
    fv_dist = min(max(abs(true_dist_atr), 0.15), 6.0)
    fv_dist = -fv_dist if true_dist_atr < 0 else fv_dist
    z_for_prob = SimpleNamespace(
        kind=kind, center=center, low=low_, high=high_,
        dist_atr=fv_dist, dist_pct=true_dist_pct, width_atr=width_atr,
        score=score, meta=meta,
    )
    try:
        out = _engine._zone_json(z_for_prob, atr, price, get_calibration(), get_prob_models())
    except Exception:
        return None
    out["distance_pct"] = round(true_dist_pct, 2)
    out["distance_atr"] = round(true_dist_atr, 2)
    out["zone_type"] = kind
    out["nearest_fallback"] = True
    return out


def scan_metrics(df, symbol: str, n_zones: int = 3, direction: str = "long",
                 tf: str = "D1", name: str | None = None) -> dict:
    """对单只标的计算主页全品种扫描的全部列。"""
    current_price = float(df["close"].iloc[-1])
    if "pct_chg" in df.columns:
        latest_pct = float(df["pct_chg"].iloc[-1])
    else:
        prev = float(df["close"].iloc[-2]) if len(df) > 1 else current_price
        latest_pct = (current_price / prev - 1) * 100 if prev else 0.0

    internal = {}
    zones, info = SREngine(n_zones=max(n_zones * 2, 6)).detect(
        df, symbol, internal=internal
    ) if len(df) >= 60 else ([], {})
    if info.get("error"):
        raise ValueError(info["error"])
    summary = build_summary(zones, df, direction, info)

    sups = [z for z in zones if z["zone_type"] == "support"]
    ress = [z for z in zones if z["zone_type"] == "resistance"]
    n_sup = min(sups, key=lambda z: abs(z["distance_atr"])) if sups else None
    n_res = min(ress, key=lambda z: abs(z["distance_atr"])) if ress else None
    nearest = summary.get("nearest")
    fallback = False

    # 严格 0.5~5 ATR 带内为空 → 用带外参考位补齐全部列，避免整排 "—"
    if nearest is None:
        nearest = _relaxed_nearest(df, symbol, direction, internal)
        fallback = nearest is not None
        if fallback:
            if nearest["zone_type"] == "support" and n_sup is None:
                n_sup = {"center": nearest["center"], "distance_pct": nearest["distance_pct"]}
            elif nearest["zone_type"] == "resistance" and n_res is None:
                n_res = {"center": nearest["center"], "distance_pct": nearest["distance_pct"]}

    row = {
        "symbol": symbol,
        "name": name or load_stock_names().get(str(symbol).strip(), str(symbol).strip()),
        "tf": tf,
        "current_price": round(current_price, 4),
        "change_pct": round(latest_pct, 2),
        "n_zones": len(zones),
        "nearest_support": n_sup["center"] if n_sup else None,
        "nearest_support_dist_pct": n_sup["distance_pct"] if n_sup else None,
        "nearest_resistance": n_res["center"] if n_res else None,
        "nearest_resistance_dist_pct": n_res["distance_pct"] if n_res else None,
        "p_touch": nearest.get("p_touch") if nearest else None,
        "p_hold": nearest.get("p_hold") if nearest else None,
        "p_effective": nearest.get("p_effective") if nearest else None,
        "edge_score": nearest["edge_score"] if nearest else None,
        "n_events": nearest["n_events"] if nearest else None,
        "width_atr": nearest["width_atr"] if nearest else None,
        "nearest_distance_pct": nearest["distance_pct"] if nearest else None,
        "nearest_distance_atr": nearest["distance_atr"] if nearest else None,
        "nearest_zone_type": nearest["zone_type"] if nearest else None,
        "nearest_fallback": fallback,
        "trend_label": summary["trend_label"],
        "trend_rank": trend_rank(summary["trend_label"]),
        "direction": direction,
        "data_bars": len(df),
        "atr_pct": info.get("atr_pct"),
        "adjusted": info.get("adjust_source") == "factor_cache",
        "adjust_source": info.get("adjust_source"),
    }
    row["long_score"] = long_score(row)
    return row
