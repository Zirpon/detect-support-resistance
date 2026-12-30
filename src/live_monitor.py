#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全盘实时监控：实时资金流 + 实时现价/涨跌幅与最新快照指标合并，服务端排序/筛选/分页。

与「写入快照」的区别：
  * 快照（scan_snapshot）是某一时刻的完整历史留档，永久保存；
  * 实时监控（本模块）不改写快照，只在内存中按 30~60 秒刷新东财全市场实时数据，
    供盘中实时监控「主力净流入 / 净占比 / 涨跌幅」等排序；
  * 如需把某一刻的实时盘面留档，可点击「保存当前实时快照」写入 SQLite 历史。
"""
from __future__ import annotations

import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Dict, List, Optional

from scripts.direct_http import direct_open
from src import scan_snapshot
from src.money_flow import (
    _is_trading_now, _ssl_ctx, fetch_market_moneyflow,
    fetch_market_moneyflow_sina,
)

_LOCK = threading.RLock()
_STATE: Dict[str, object] = {
    "flows": {},
    "ts": 0.0,
    "snap_id": None,
    "rows": [],
    "refreshing": False,
    "error": "",
    "progress": "",
    "last_attempt": 0.0,
    "em_count": 0,
}

TTL_TRADING = 30.0
TTL_IDLE = 300.0


def _ttl() -> float:
    # 东财限流走新浪兜底时（单次约 40 秒），拉长间隔避免持续打满新浪接口
    if _STATE.get("ts") and int(_STATE.get("em_count") or 0) < 1000:
        return 60.0 if _is_trading_now() else 300.0
    return TTL_TRADING if _is_trading_now() else TTL_IDLE


def _merge(base_rows: List[dict], flows: Dict[str, dict]) -> List[dict]:
    out = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in base_rows:
        row = dict(r)
        fl = flows.get(str(row.get("symbol") or ""))
        if fl:
            for c in ("main_net", "main_pct", "xl", "l", "m", "s"):
                if fl.get(c) is not None:
                    row[c] = fl[c]
            if fl.get("amount") is not None:
                row["amount"] = fl["amount"]
            if fl.get("vwap") is not None:
                row["vwap"] = fl["vwap"]
            if fl.get("price") is not None:
                row["current_price"] = fl["price"]
            if fl.get("pct") is not None:
                row["change_pct"] = fl["pct"]
            if fl.get("main_net") is not None or fl.get("main_pct") is not None:
                row["flow_src"] = fl.get("flow_src") or fl.get("src") or "eastmoney_clist"
                row["flow_ts"] = datetime.fromtimestamp(fl["ts"]).strftime("%Y-%m-%d %H:%M:%S") \
                    if fl.get("ts") else now_str
        out.append(row)
    return out


def _sina_prefix(code: str) -> str:
    return "sh" if code[:1] in ("5", "6", "9") else ("bj" if code[:3] == "920" else "sz")


def _fetch_sina_quotes(codes: List[str]) -> Dict[str, dict]:
    """新浪批量实时行情兜底（400 只/批，约 3~6 秒/全市场），提供现价与涨跌幅。"""
    def _one_batch(batch: List[str]) -> Dict[str, dict]:
        url = "https://hq.sinajs.cn/list=" + ",".join(_sina_prefix(c) + c for c in batch)
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn/",
            "User-Agent": "Mozilla/5.0"})
        try:
            with direct_open(req, timeout=10, ctx=_ssl_ctx()) as resp:
                text = resp.read().decode("gbk", "replace")
        except Exception:
            return {}
        out = {}
        for line in text.splitlines():
            m = urllib.parse.unquote(line).strip()
            if not m.startswith('var hq_str_') or '="' not in m:
                continue
            head, rest = m.split('="', 1)
            code = head.replace("var hq_str_", "")[2:]
            parts = rest.rstrip('";').split(",")
            if len(parts) < 8:
                continue
            try:
                price = float(parts[3] or 0)
                prev = float(parts[2] or 0)
                amt = float(parts[7] or 0)
            except ValueError:
                continue
            if price <= 0 or prev <= 0:
                continue   # 未开盘 / 停牌：保留快照已有价格，不伪造 0%
            out[code] = {"price": price, "pct": round((price - prev) / prev * 100, 3),
                         "amount": amt, "name": parts[0]}
        return out

    batches = [codes[i:i + 400] for i in range(0, len(codes), 400)]
    out: Dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for d in ex.map(_one_batch, batches):
            out.update(d)
    return out


def _do_refresh(force: bool = False):
    with _LOCK:
        now = time.time()
        if _STATE["refreshing"]:
            return
        if not force and _STATE["ts"] and now - _STATE["ts"] < _ttl():
            return
        _STATE.update({"refreshing": True, "error": "", "progress": "正在拉取全市场实时资金流…",
                       "last_attempt": now})
    try:
        def _prog(page, pages, total, got, msg):
            with _LOCK:
                _STATE["progress"] = msg or f"第 {page}/{pages} 页 · 已获取 {got} 只"

        base = scan_snapshot.get_snapshot_rows(scan_snapshot.get_latest_id())
        codes = [str(r.get("symbol") or "") for r in base]
        flows = fetch_market_moneyflow(progress=_prog, sina_fallback=False)
        em_count = len(flows)
        if em_count < 1000 and codes:
            # 东财限流时：新浪日级资金流（盘中累计）兜底 + 新浪实时行情补全现价/涨跌幅
            with _LOCK:
                _STATE["progress"] = "东财限流，切换新浪资金流与实时行情兜底…"
            sina_flows = fetch_market_moneyflow_sina(codes, progress=_prog, max_workers=24)
            flows.update(sina_flows)
            quotes = _fetch_sina_quotes(codes)
            for c, q in quotes.items():
                fl = flows.setdefault(c, {"ts": int(time.time()), "flow_src": "sina_realtime"})
                for k, v in q.items():
                    if v is not None:
                        fl[k] = v
                if not fl.get("flow_src"):
                    fl["flow_src"] = "sina_daily"
            with _LOCK:
                _STATE["progress"] = ""
        with _LOCK:
            if not flows:
                _STATE["error"] = "实时数据源暂不可用，保留上次数据"
            else:
                _STATE["flows"] = flows
                _STATE["ts"] = time.time()
                _STATE["em_count"] = em_count
                sid = scan_snapshot.get_latest_id()
                if sid != _STATE["snap_id"] or not _STATE["rows"]:
                    _STATE["snap_id"] = sid
                    _STATE["rows"] = base
                _STATE["rows"] = _merge(_STATE["rows"], flows)
                _STATE["progress"] = ""
                if em_count < 1000:
                    _STATE["error"] = f"东财限流，已用新浪兜底 {len(flows)} 只"
    except Exception as e:
        with _LOCK:
            _STATE["error"] = str(e)[:200]
            _STATE["progress"] = ""
    finally:
        with _LOCK:
            _STATE["refreshing"] = False


def _ensure_rows() -> Optional[List[dict]]:
    """确保基准快照行与缓存一致；快照更新后自动重新加载。"""
    sid = scan_snapshot.get_latest_id()
    if sid is None:
        return None
    with _LOCK:
        if sid != _STATE["snap_id"] or not _STATE["rows"]:
            _STATE["snap_id"] = sid
            _STATE["rows"] = scan_snapshot.get_snapshot_rows(sid)
            if _STATE["flows"]:
                _STATE["rows"] = _merge(_STATE["rows"], _STATE["flows"])
        return list(_STATE["rows"])


def status() -> dict:
    with _LOCK:
        ts = float(_STATE["ts"] or 0)
        return {
            "live": True,
            "trading": _is_trading_now(),
            "live_ts": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "",
            "age": round(time.time() - ts, 1) if ts else None,
            "covers": len(_STATE["flows"]),
            "em_count": int(_STATE.get("em_count") or 0),
            "rows": len(_STATE["rows"]),
            "snap_id": _STATE["snap_id"],
            "refreshing": bool(_STATE["refreshing"]),
            "progress": _STATE["progress"],
            "error": _STATE["error"],
            "ttl": _ttl(),
        }


def query(sort_key: str = "main_net", desc: bool = True, page: int = 1,
          page_size: int = 100, q: str = "", filters=None,
          force: bool = False) -> dict:
    rows = _ensure_rows()
    if rows is None:
        return {"ready": False, "rows": [], "summary": None, "total_filtered": 0, "live": True}
    with _LOCK:
        stale = (not _STATE["ts"]) or (time.time() - _STATE["ts"] > _ttl())
        has_data = bool(_STATE["ts"])
    if force or stale:
        if has_data and not force:
            # 已有数据：后台刷新，前端立即得到上一轮结果，不卡顿
            t = threading.Thread(target=_do_refresh, args=(force,), daemon=True)
            t.start()
        else:
            _do_refresh(force)
    rows = _ensure_rows() or []
    conds, where_sql = scan_snapshot.parse_filters(filters)
    filtered = scan_snapshot.filter_rows_py(rows, q, conds)
    key = sort_key if sort_key in scan_snapshot.SORT_COLUMNS else "main_net"
    ordered = scan_snapshot.sort_rows_py(filtered, key, desc)
    size = max(10, min(int(page_size or 100), 500))
    total = len(ordered)
    pages = max(1, (total + size - 1) // size)
    page = max(1, min(int(page or 1), pages))
    start = (page - 1) * size
    st = status()
    sid = st["snap_id"]
    meta = scan_snapshot.list_history(limit=1)
    snap_ts = meta[0]["ts"] if meta else ""
    return {
        "ready": True, "live": True, "snap_id": sid,
        "summary": {
            "total": total, "analyzed": len(rows), "failed": 0,
            "tf": "D1", "direction": "long", "sort_by": key, "sort_desc": bool(desc),
            "source": "live", "snapshot_ts": snap_ts,
            "moneyflow_ts": st["live_ts"], "moneyflow_count": st["covers"],
            "trading": st["trading"], "live_ts": st["live_ts"],
            "n_stock": sum(1 for r in rows if r.get("asset_type") == "股票"),
            "n_etf": sum(1 for r in rows if r.get("asset_type") == "ETF"),
            "n_lof": sum(1 for r in rows if r.get("asset_type") == "LOF"),
        },
        "rows": ordered[start:start + size],
        "total_filtered": total, "page": page, "pages": pages, "page_size": size,
        "sort_by": key, "sort_desc": bool(desc), "q": (q or "").strip(),
        "filters": conds, "where_sql": where_sql,
        "status": st,
    }


def save_snapshot(source: str = "live") -> Optional[int]:
    """把当前实时盘面落盘为一份新的历史快照。"""
    rows = _ensure_rows()
    if not rows:
        return None
    st = status()
    summary = {
        "total": len(rows), "analyzed": len(rows), "failed": 0,
        "tf": "D1", "direction": "long", "source": source,
        "n_up": sum(1 for r in rows if r.get("trend_label") == "上涨"),
        "n_down": sum(1 for r in rows if r.get("trend_label") == "下跌"),
        "moneyflow_count": st["covers"],
    }
    return scan_snapshot.write_snapshot(
        {"summary": summary, "rows": rows, "errors": []}, source=source)
