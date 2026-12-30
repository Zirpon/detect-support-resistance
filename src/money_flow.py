#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时资金流（主力净流入 / 超大单 / 大单 / 中单 / 小单）批量获取。

数据源：东方财富免费实时接口 push2.eastmoney.com（无需 Key）。
口径说明：各家（同花顺/东财）对「主力单」的判定阈值不同，数字不会与
同花顺客户端完全一致，但方向与量级一致；盘中实时更新，收市后定格。
盘中行为与同花顺资金分析窗口一致。

主力持仓成本为同花顺私有模型，无法获取原值；这里用当日成交均价
VWAP（成交额/成交量）作为近似参考。
"""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

try:
    from scripts.direct_http import direct_open  # noqa: E402
except ImportError:  # 被 src.* 方式导入时补 scripts 路径
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(
        _os.path.abspath(__file__))), "scripts"))
    from scripts.direct_http import direct_open  # noqa: E402

_HEADERS = {"Referer": "https://quote.eastmoney.com/",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36"}
BATCH_SIZE = 80
TTL_TRADING = 30.0   # 盘中缓存秒数
TTL_IDLE = 600.0     # 盘后缓存秒数

# 全市场资金流排行：A股全部板块 + 北交所 + ETF + LOF（覆盖本地 7757 品种的绝大多数）
_MARKET_FS = ("m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:7,m:1+t:3,"
              "m:0+t:81+s:2048,b:MK0021,b:MK0022,b:MK0023,b:MK0024,b:MK0827")
_MARKET_FIELDS = "f12,f14,f2,f3,f5,f6,f62,f66,f72,f78,f84,f184"


def _to_num(v):
    try:
        return float(v) if v not in (None, "-", "") else None
    except (TypeError, ValueError):
        return None

# 东财按 IP 限流（突发请求会直接断连），镜像主机轮换 + 全局最小间隔 + 退避重试
_EM_HOSTS = ["push2.eastmoney.com", "1.push2.eastmoney.com",
             "2.push2.eastmoney.com", "push2delay.eastmoney.com"]
_HIS_HOSTS = ["push2his.eastmoney.com", "1.push2his.eastmoney.com",
              "2.push2his.eastmoney.com"]
_MIN_INTERVAL = 0.3
_last_req = 0.0

_cache: Dict[str, tuple] = {}   # code -> (ts, flow_dict)
_lock = threading.Lock()


def _throttle(min_interval: float = None):
    """全局请求节奏控制：相邻东财请求至少间隔 _MIN_INTERVAL 秒。"""
    global _last_req
    gap = _MIN_INTERVAL if min_interval is None else min_interval
    with _lock:
        wait = gap - (time.time() - _last_req)
        if wait > 0:
            time.sleep(wait)
        _last_req = time.time()


def _get_json(path_and_query: str, timeout: int = 12, retries: int = 3,
              his: bool = False, min_interval: float = None):
    """带镜像轮换与退避重试的 GET；path_and_query 不含主机名。"""
    hosts = _HIS_HOSTS if his else _EM_HOSTS
    last = None
    for i in range(retries):
        url = f"https://{hosts[i % len(hosts)]}{path_and_query}"
        _throttle(min_interval)
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with direct_open(req, timeout=timeout, ctx=_ssl_ctx()) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(min(6.0, 1.2 * (i + 1)))
    raise last


def _is_trading_now() -> bool:
    """北京时间周一至周五 09:25-11:35 / 12:55-15:05。"""
    from datetime import datetime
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


def _secid(code: str) -> str:
    """6位代码 → 东财 secid：沪市(6/5/900)=1.x，深市/北交所=0.x。"""
    c = str(code).strip()
    if c[:1] in ("6", "5") or c[:3] == "900":
        return "1." + c
    return "0." + c   # 深市 0/3、北交所 4/8/920


def _ssl_ctx():
    """certifi CA，避免部分 Python 环境缺系统证书（与 update_latest 一致）。"""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _fetch_batch(codes: List[str]) -> Dict[str, dict]:
    payload = _get_json("/api/qt/ulist.np/get?ut=" + _UT +
                        "&fltt=2&invt=2&fields=f12,f14,f2,f3,f5,f6,f62,f66,f72,f78,f84,f184&secids="
                        + urllib.parse.quote(
                            ",".join(_secid(c) for c in codes), safe=",."))
    out: Dict[str, dict] = {}
    data = (payload or {}).get("data") or {}
    for row in (data.get("diff") or []):
        code = str(row.get("f12") or "")
        if not code:
            continue
        vol = _to_num(row.get("f5"))       # 手
        amt = _to_num(row.get("f6"))       # 元
        vwap = round(amt / (vol * 100.0), 4) if vol and amt else None
        flow = {
            "name": row.get("f14") or "",
            "price": _to_num(row.get("f2")),
            "pct": _to_num(row.get("f3")),
            "main_net": _to_num(row.get("f62")),     # 主力净流入（元）
            "main_pct": _to_num(row.get("f184")),    # 主力净占比（%）
            "xl": _to_num(row.get("f66")),           # 超大单净流入
            "l": _to_num(row.get("f72")),            # 大单净流入
            "m": _to_num(row.get("f78")),            # 中单净流入
            "s": _to_num(row.get("f84")),            # 小单净流入
            "amount": amt,
            "vwap": vwap,                          # 近似主力持仓成本
            "ts": int(time.time()),
        }
        # ETF/部分品种实时接口返回全空字段（无主力单分类）→ 视为无数据，交给日级兜底
        if flow["main_net"] is None and flow["xl"] is None and flow["main_pct"] is None:
            continue
        out[code] = flow
    return out


def fetch_moneyflow(codes: List[str], force: bool = False) -> Dict[str, dict]:
    """批量获取资金流，带缓存。返回 {code: flow_dict}（仅含请求中存在的标的）。"""
    wanted = []
    seen = set()
    for c in codes:
        c = str(c).strip()
        if len(c) == 6 and c.isdigit() and c not in seen:
            seen.add(c)
            wanted.append(c)
    if not wanted:
        return {}
    ttl = TTL_TRADING if _is_trading_now() else TTL_IDLE
    now = time.time()
    missing = []
    with _lock:
        for c in wanted:
            hit = _cache.get(c)
            if force or not hit or now - hit[0] > ttl:
                missing.append(c)
    if missing:
        batches = [missing[i:i + BATCH_SIZE] for i in range(0, len(missing), BATCH_SIZE)]
        got: Dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=3) as ex:
            futures = [ex.submit(_fetch_batch, b) for b in batches]
            for fut in as_completed(futures):
                try:
                    got.update(fut.result())
                except Exception:
                    pass   # 单批失败不影响其他批
        with _lock:
            for c, flow in got.items():
                _cache[c] = (time.time(), flow)
    with _lock:
        out = {c: dict(_cache[c][1]) for c in wanted if c in _cache}
    # daykline 兜底：实时接口被限流/失败时，用日级资金流补（该路径更稳定）
    still = [c for c in wanted if c not in out]
    if still and len(still) <= 50:
        for c in still:
            try:
                fb = _daily_fallback(c) or _sina_daily_fallback(c)
                if fb:
                    out[c] = fb
            except Exception:
                pass
    return out


_SINA_LOCAL = threading.local()


def _sina_session():
    """线程内复用 TCP/TLS 连接：新浪单只请求从 ~170ms 降到 ~8ms（全市场 ~1 分钟）。"""
    import requests
    s = getattr(_SINA_LOCAL, "s", None)
    if s is None:
        s = requests.Session()
        s.trust_env = False   # 绕过失效的本地代理（同 direct_open）
        s.headers.update({
            "Referer": "https://finance.sina.com.cn/",
            "User-Agent": _HEADERS["User-Agent"],
        })
        _SINA_LOCAL.s = s
    return s


def _sina_daily_fast(code: str) -> dict | None:
    """连接池版新浪日级资金流（num=1，仅取最新交易日）。"""
    code = str(code).strip()
    c = _secid(code).split(".")[1]
    prefix = "sh" if c[:1] in ("5", "6") or c[:3] == "900" else "sz"
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
           "json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs?page=1&num=1"
           "&sort=opendate&asc=0&daima=" + prefix + c)
    try:
        resp = _sina_session().get(url, timeout=8)
        rows = resp.json()
        if not rows:
            return None
        latest = max(rows, key=lambda r: str(r.get("opendate") or ""))
        net = _to_num(latest.get("netamount"))
        r0 = _to_num(latest.get("r0_net"))
        ratio = _to_num(latest.get("ratioamount"))
        if net is None:
            return None
        pct = (ratio * 100 if ratio is not None and abs(ratio) < 1 else ratio)
        flow = {
            "name": "", "price": _to_num(latest.get("trade")), "pct": None,
            "main_net": net, "main_pct": pct,
            "xl": r0, "l": (net - r0) if (r0 is not None) else None,
            "m": None, "s": None, "amount": None, "vwap": None,
            "src": "sina_daily", "flow_src": "sina_daily", "date": latest.get("opendate"),
            "ts": int(time.time()),
        }
        with _lock:
            _cache[code] = (time.time() - TTL_IDLE / 2, flow)
        return dict(flow)
    except Exception:
        return None


def fetch_market_moneyflow_sina(codes: List[str], progress=None,
                                max_workers: int = 16) -> Dict[str, dict]:
    """东财限流时的全市场兜底：新浪日级资金流（连接池并发，约 1 分钟/7600 只）。

    口径与东财实时略有差异，flow_src='sina_daily'，页面会标明来源。
    """
    wanted = [str(c).strip() for c in codes
              if len(str(c).strip()) == 6 and str(c).strip().isdigit()]
    out: Dict[str, dict] = {}
    n = len(wanted)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_sina_daily_fast, c): c for c in wanted}
        for i, fut in enumerate(as_completed(futures), 1):
            c = futures[fut]
            try:
                fl = fut.result()
                if fl:
                    out[c] = fl
            except Exception:
                pass
            if progress and (i % 200 == 0 or i == n):
                progress(i, n, n, len(out), f"新浪日级兜底 {i}/{n} 只")
    return out


def fetch_market_moneyflow(progress=None, max_pages: int = 120,
                           min_interval: float = 0.35,
                           fallback_codes: Optional[List[str]] = None,
                           sina_fallback: bool = False) -> Dict[str, dict]:
    """全市场资金流排行分页抓取（东财 clist，每页 100 只，约 75 页 ≈ 30~50 秒）。

    progress(page, pages, total, got, msg) 可选回调，用于每日任务/后台扫描进度展示。
    成功抓到的记录同步写入进程内缓存，单品种详情与按需接口直接复用。
    """
    out: Dict[str, dict] = {}
    page = 1
    total = None
    fs = urllib.parse.quote(_MARKET_FS, safe=":,+")
    while page <= max_pages:
        q = (f"/api/qt/clist/get?pn={page}&pz=100&po=1&np=1&fltt=2&invt=2"
             f"&fid=f62&fs={fs}&fields={_MARKET_FIELDS}&ut={_UT}")
        try:
            payload = _get_json(q, timeout=15, retries=4, min_interval=min_interval)
        except Exception as e:
            if progress:
                progress(page, max_pages, total, len(out), f"第 {page} 页请求失败：{e}")
            break
        data = (payload or {}).get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        total = data.get("total") or total
        if not diff:
            break
        now = int(time.time())
        for row in diff:
            code = str(row.get("f12") or "").strip()
            if len(code) != 6 or not code.isdigit():
                continue
            vol = _to_num(row.get("f5"))       # 手
            amt = _to_num(row.get("f6"))       # 元
            vwap = round(amt / (vol * 100.0), 4) if vol and amt else None
            flow = {
                "name": row.get("f14") or "",
                "price": _to_num(row.get("f2")),
                "pct": _to_num(row.get("f3")),
                "main_net": _to_num(row.get("f62")),
                "main_pct": _to_num(row.get("f184")),
                "xl": _to_num(row.get("f66")),
                "l": _to_num(row.get("f72")),
                "m": _to_num(row.get("f78")),
                "s": _to_num(row.get("f84")),
                "amount": amt,
                "vwap": vwap,
                "src": "eastmoney_clist", "flow_src": "eastmoney_clist",
                "ts": now,
            }
            if flow["main_net"] is None and flow["main_pct"] is None and flow["xl"] is None:
                continue
            out[code] = flow
        pages = max(1, math.ceil((total or 0) / 100.0))
        if progress:
            progress(page, pages, total, len(out), "")
        if len(diff) < 100 or (total and page * 100 >= total):
            break
        page += 1
    if out:
        now = time.time()
        with _lock:
            for c, flow in out.items():
                _cache[c] = (now, flow)
    # 东财被限流（几乎无结果）时，可选启用新浪日级兜底，保证全市场列不出现大片 "—"
    if sina_fallback and fallback_codes and len(out) < 1000:
        missing = [c for c in fallback_codes if c not in out]
        got = fetch_market_moneyflow_sina(missing, progress=progress)
        out.update(got)
    return out


def _sina_daily_fallback(code: str) -> dict | None:
    """第二级兜底：新浪日级资金流（东财全面限流时仍可用）。

    新浪口径：netamount≈主力净流入（特大单+大单），r0_net=特大单净流入。
    数据为收盘后更新，非盘中实时；标注 src='sina_daily'。
    """
    code = str(code).strip()
    c = _secid(code).split(".")[1]
    prefix = "sh" if c[:1] in ("5", "6") or c[:3] == "900" else "sz"
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
           "json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs?page=1&num=10&daima="
           + prefix + c)
    try:
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn/",
            "User-Agent": _HEADERS["User-Agent"]})
        with direct_open(req, timeout=10, ctx=_ssl_ctx()) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not rows:
            return None
        latest = max(rows, key=lambda r: str(r.get("opendate") or ""))

        def _f(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        net = _f(latest.get("netamount"))
        r0 = _f(latest.get("r0_net"))
        if net is None:
            return None
        flow = {"name": "", "price": _f(latest.get("trade")), "pct": None,
                "main_net": net,
                "main_pct": (_f(latest.get("ratioamount")) or 0) * 100
                if _f(latest.get("ratioamount")) is not None and
                abs(_f(latest.get("ratioamount"))) < 1 else _f(latest.get("ratioamount")),
                "xl": r0, "l": (net - r0) if (net is not None and r0 is not None) else None,
                "m": None, "s": None,
                "amount": None, "vwap": None,
                "src": "sina_daily", "flow_src": "sina_daily", "date": latest.get("opendate"),
                "ts": int(time.time())}
        with _lock:
            _cache[code] = (time.time() - TTL_IDLE / 2, flow)
        return dict(flow)
    except Exception:
        return None


def _daily_fallback(code: str) -> dict | None:
    """实时接口失败时的兜底：最近一个交易日的日级资金流。"""
    code = str(code).strip()
    try:
        payload = _get_json(
            f"/api/qt/stock/fflow/daykline/get?lmt=1&klt=101&secid={_secid(code)}"
            "&fields1=f1,f2,f3,f7&ut=" + _UT +
            "&fields2=f51,f52,f53,f54,f55,f56,f57", his=True, retries=2)
        rows = ((payload or {}).get("data") or {}).get("klines") or []
        if not rows:
            return None
        parts = rows[-1].split(",")
        if len(parts) < 7:
            return None

        def _f(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        flow = {"name": "", "price": None, "pct": None,
                "main_net": _f(parts[1]), "main_pct": _f(parts[6]),
                "xl": _f(parts[5]), "l": _f(parts[4]),
                "m": _f(parts[3]), "s": _f(parts[2]),
                "amount": None, "vwap": None,
                "src": "daily_fallback", "flow_src": "daily_fallback", "date": parts[0], "ts": int(time.time())}
        with _lock:
            _cache[code] = (time.time() - TTL_IDLE / 2, flow)
        return dict(flow)
    except Exception:
        return None


def cache_size() -> int:
    with _lock:
        return len(_cache)


# ---------------------------------------------------------------------------
# 资金流曲线：分时（当日）+ 近 N 日
# ---------------------------------------------------------------------------
_UT = "fa5fd1943c7b386f172d6893dbfba10b"

_charts_cache: Dict[str, tuple] = {}   # code -> (ts, chart_dict)
CHART_TTL_TRADING = 60.0
CHART_TTL_IDLE = 1800.0


def _cumsum(vals):
    out, acc = [], 0.0
    for v in vals:
        acc += v or 0.0
        out.append(round(acc, 2))
    return out


def _is_cumulative(series, anchor):
    """判断序列是否已是累计值：末值应≈当日累计总量 anchor（实时 f62）。"""
    if not series or anchor is None:
        return False
    last = series[-1] or 0.0
    return abs(last - anchor) <= max(1.0, 0.05 * abs(anchor)) and last != 0


def fetch_intraday_flow(code: str) -> dict:
    """当日分钟级主力资金流。

    分钟级接口字段存在两种口径（不同时期东财实现不一），运行时自动判别：
      A) f52=主力流入, f53=主力流出, f54=主力净流入（净=流入-流出）
      B) f52=主力净流入, f53=小单净, f54=中单净, f55=大单净, f56=超大单净
    判别依据：A 口径下 f54 ≈ f52 - f53 的样本占比应过半。
    已知当日累计总量（实时 f62）用于判别序列是否本身已是累计值。
    """
    code = str(code).strip()
    secid = _secid(code)
    try:
        payload = _get_json(
            f"/api/qt/stock/fflow/kline/get?lmt=0&klt=1&secid={secid}"
            "&fields1=f1,f2,f3,f7&ut=" + _UT +
            "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
            his=True)
        rows = ((payload or {}).get("data") or {}).get("klines") or []
    except Exception:
        rows = []
    times, vals = [], []
    for row in rows:
        parts = row.split(",")
        if len(parts) < 7:
            continue
        try:
            v = [float(x) if x not in ("-", "") else 0.0 for x in parts[1:7]]
        except ValueError:
            continue
        times.append(parts[0][-5:] if len(parts[0]) > 5 else parts[0])   # HH:MM
        vals.append(v)
    inflow = outflow = net = xl = l = None
    layout = None
    if vals:
        votes = 0
        total = 0
        for v in vals:
            if abs(v[0]) + abs(v[1]) > 0:
                total += 1
                if abs(v[2] - (v[0] - v[1])) <= max(1.0, 0.05 * max(abs(v[0]), abs(v[1]))):
                    votes += 1
        layout = "A" if total and votes >= total * 0.6 else "B"
        anchor = None
        try:
            rt = fetch_moneyflow([code])
            anchor = (rt.get(code) or {}).get("main_net")
        except Exception:
            anchor = None
        if layout == "A":
            ins = [v[0] for v in vals]
            outs = [v[1] for v in vals]
            nets = [v[2] for v in vals]
            if _is_cumulative(nets, anchor):
                inflow, outflow, net = ins, outs, nets
            else:
                inflow, outflow, net = _cumsum(ins), _cumsum(outs), _cumsum(nets)
        else:
            nets = [v[0] for v in vals]
            net = nets if _is_cumulative(nets, anchor) else _cumsum(nets)
            xl = _cumsum([v[5] for v in vals])
            l = _cumsum([v[4] for v in vals])
    return {"times": times, "inflow": inflow, "outflow": outflow,
            "net": net, "xl": xl, "l": l, "layout": layout}


def fetch_intraday_cost(code: str) -> dict:
    """当日分时主力成本近似：累计成交额/累计成交量（VWAP），新浪1分钟K线。

    新浪分钟数据收盘后仍保留最近一个交易日，因此盘后/凌晨也能看到
    最近一个交易日的成本曲线。
    """
    try:
        from src.live_kline import _fetch_sina
        df = _fetch_sina(str(code).strip(), 1, 241)
        if df is None or df.empty:
            return {}
        df = df[df["date"].dt.date == df["date"].dt.date.max()]   # 只留最近一个交易日
        if df.empty:
            return {}
        vol = (df["volume"] * 100.0).to_numpy()          # 手 → 股
        amt = (df["close"] * df["volume"] * 100.0).to_numpy()  # 近似成交额
        cum_amt = amt.cumsum()
        cum_vol = vol.cumsum()
        cost = [round(a / v, 4) if v > 0 else None
                for a, v in zip(cum_amt, cum_vol)]
        times = [t.strftime("%H:%M") for t in df["date"]]
        return {"times": times, "cost": cost,
                "date": str(df["date"].iloc[0])[:10]}
    except Exception:
        return {}


def fetch_daily_flow(code: str, days: int = 20) -> dict:
    """近 N 个交易日主力资金流（净流入/超大单/大单）+ 日成本近似。

    日级 daykline 字段语义已实测锁定：
      f51=日期, f52=主力净流入, f53=小单净, f54=中单净, f55=大单净,
      f56=超大单净, f57=主力净占比(%)
    日成本 ≈ (开+高+低+收)/4，来自新浪日K线（与本地 parquet 同源口径）。
    """
    code = str(code).strip()
    secid = _secid(code)
    dates, main_net, xl, l, pct = [], [], [], [], []
    try:
        payload = _get_json(
            f"/api/qt/stock/fflow/daykline/get?lmt={days}&klt=101&secid={secid}"
            "&fields1=f1,f2,f3,f7&ut=" + _UT +
            "&fields2=f51,f52,f53,f54,f55,f56,f57", his=True)
        for row in ((payload or {}).get("data") or {}).get("klines") or []:
            parts = row.split(",")
            if len(parts) < 7:
                continue
            try:
                dates.append(parts[0])
                main_net.append(float(parts[1]))
                pct.append(float(parts[6]))
                xl.append(float(parts[5]))
                l.append(float(parts[4]))
            except ValueError:
                continue
    except Exception:
        pass
    if not dates:
        # 东财 daykline 失败（限流）→ 新浪日级资金流兜底
        try:
            c0 = _secid(code).split(".")[1]
            prefix = "sh" if c0[:1] in ("5", "6") or c0[:3] == "900" else "sz"
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                   "json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs?page=1&num="
                   + str(days) + "&daima=" + prefix + c0)
            req = urllib.request.Request(url, headers={
                "Referer": "https://finance.sina.com.cn/",
                "User-Agent": _HEADERS["User-Agent"]})
            with direct_open(req, timeout=10, ctx=_ssl_ctx()) as resp:
                rows = json.loads(resp.read().decode("utf-8")) or []
            rows.sort(key=lambda r: str(r.get("opendate") or ""))

            def _f(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return None
            for r in rows:
                net = _f(r.get("netamount"))
                r0 = _f(r.get("r0_net"))
                dates.append(str(r.get("opendate") or ""))
                main_net.append(net)
                xl.append(r0)
                l.append((net - r0) if (net is not None and r0 is not None) else None)
                pct.append(None)
        except Exception:
            pass
        if len(dates) > days:   # 新浪接口可能忽略 num 参数，截取最近 days 日
            dates, main_net, xl, l, pct = (dates[-days:], main_net[-days:],
                                           xl[-days:], l[-days:], pct[-days:])
    cost = []
    try:
        from src.live_kline import _fetch_sina
        df = _fetch_sina(code, 240, days)
        if df is not None and not df.empty:
            m = dict(zip(df["date"].dt.strftime("%Y-%m-%d"),
                         ((df["open"] + df["high"] + df["low"] + df["close"]) / 4).round(3)))
            cost = [m.get(d) for d in dates]
    except Exception:
        pass
    return {"dates": dates, "main_net": main_net, "xl": xl, "l": l,
            "pct": pct, "cost": cost}


def fetch_flow_chart(code: str, days: int = 20, force: bool = False) -> dict:
    """分时 + 日线资金流曲线数据（带缓存）。"""
    code = str(code).strip()
    ttl = CHART_TTL_TRADING if _is_trading_now() else CHART_TTL_IDLE
    now = time.time()
    with _lock:
        hit = _charts_cache.get(code)
        if hit and not force and now - hit[0] < ttl:
            return hit[1]
    chart = {
        "code": code,
        "intraday": fetch_intraday_flow(code),
        "cost": fetch_intraday_cost(code),
        "daily": fetch_daily_flow(code, days),
    }
    with _lock:
        _charts_cache[code] = (time.time(), chart)
    return chart
