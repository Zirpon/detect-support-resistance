#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""试跑历史与信号回测报告持久化（SQLite）。

服务启动时 init_db() 建表并自动迁移历史 gzip 存档，之后所有查询都走 SQL
按需读取：分页/筛选/排序下推数据库，只取当前页需要的行，不再整包解压。
  - trial_meta      : 每次试跑的轻量元数据（时间、指标、范围、汇总统计、信号分布）
  - trial_results   : 每只标的的结果行（可按代码/趋势/最新K线信号筛选与排序）
  - trial_events    : 信号事件明细（回测的事实依据，避免用未来公式重算产生前视偏差）
  - trial_errors    : 试跑失败明细
  - backtest_reports: 回测报告存档
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HIST_DIR = ROOT / "data" / "trial_history"
DB_PATH = ROOT / "data" / "trial_history.db"
BT_DIR = HIST_DIR / "backtests"
INDEX_FILE = HIST_DIR / "index.json"
BT_INDEX = BT_DIR / "index.json"

MAX_RECORDS = 30
MAX_BACKTESTS = 20
_lock = threading.RLock()
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_meta (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    indicator TEXT,
    indicator_name TEXT,
    meta_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trial_meta_ts ON trial_meta(ts DESC);
CREATE INDEX IF NOT EXISTS idx_trial_meta_ind ON trial_meta(indicator);

CREATE TABLE IF NOT EXISTS trial_results (
    trial_id TEXT NOT NULL,
    ord INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT,
    sector TEXT,
    kind TEXT,
    trend_label TEXT,
    change_pct REAL,
    long_score REAL,
    latest_date TEXT,
    last_signals TEXT NOT NULL DEFAULT '[]',
    data_json TEXT NOT NULL,
    PRIMARY KEY (trial_id, ord)
);
CREATE INDEX IF NOT EXISTS idx_trial_results_sym ON trial_results(trial_id, symbol);
CREATE INDEX IF NOT EXISTS idx_trial_results_trend ON trial_results(trial_id, trend_label);
CREATE INDEX IF NOT EXISTS idx_trial_results_score ON trial_results(trial_id, long_score);

CREATE TABLE IF NOT EXISTS trial_events (
    trial_id TEXT NOT NULL,
    ord INTEGER NOT NULL,
    symbol TEXT,
    date TEXT,
    kind TEXT,
    side TEXT,
    indicator_id TEXT,
    data_json TEXT NOT NULL,
    PRIMARY KEY (trial_id, ord)
);
CREATE INDEX IF NOT EXISTS idx_trial_events_kind ON trial_events(trial_id, kind);
CREATE INDEX IF NOT EXISTS idx_trial_events_sym ON trial_events(trial_id, symbol);

CREATE TABLE IF NOT EXISTS trial_errors (
    trial_id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backtest_reports (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    meta_json TEXT NOT NULL,
    report_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bt_ts ON backtest_reports(ts DESC);
"""


def conn() -> sqlite3.Connection:
    """每个线程复用一条 SQLite 连接；WAL 模式支持试跑写入与页面查询并发。"""
    c = getattr(_local, "conn", None)
    if c is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(DB_PATH), timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA cache_size=-32000")
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("PRAGMA busy_timeout=30000")
        _local.conn = c
    return c


def _read_json(path: Path, default: Any):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _read_index(path: Path) -> list:
    d = _read_json(path, {})
    return d.get("entries", []) if isinstance(d, dict) else []


def _read_gz(path: Path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, EOFError):
        return None


def _read_ndjson_gz(path: Path) -> list:
    out = []
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except (OSError, EOFError):
        pass
    return out


def _id_valid(tid: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{14}-[0-9a-f]{6}", tid or ""))


def _new_id() -> tuple[str, str]:
    now = datetime.now()
    return now.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6], now.strftime("%Y-%m-%d %H:%M:%S")


def source_hash(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def _trim_meta_scope(scope: dict | None) -> dict:
    """只保留可 JSON 化的范围描述，避免把 pandas / set 之类对象落盘。"""
    if not isinstance(scope, dict):
        return {}
    out = {}
    for k, v in scope.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [str(x) for x in v][:50]
        elif isinstance(v, dict):
            out[k] = {str(a): (str(b) if not isinstance(b, (int, float, bool)) else b)
                      for a, b in list(v.items())[:20]}
        else:
            out[k] = str(v)
    return out


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _load(s: str | None, default: Any = None):
    if not s:
        return default
    try:
        return json.loads(s)
    except ValueError:
        return default


def _num(v):
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _insert_trial(meta: dict, results: list, events: list, errs: list):
    """把一次试跑的完整数据写入 SQLite（单事务）。"""
    c = conn()
    tid = meta["id"]
    with c:
        c.execute(
            "INSERT OR REPLACE INTO trial_meta(id,ts,indicator,indicator_name,meta_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (tid, meta.get("ts", ""), meta.get("indicator", ""), meta.get("indicator_name", ""),
             _dump(meta), datetime.now().timestamp()),
        )
        c.executemany(
            "INSERT OR REPLACE INTO trial_results"
            "(trial_id,ord,symbol,name,sector,kind,trend_label,change_pct,long_score,latest_date,last_signals,data_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (tid, i, str(r.get("symbol") or ""), r.get("name"), r.get("sector"), r.get("kind"),
                 r.get("trend_label"), _num(r.get("change_pct")), _num(r.get("long_score")),
                 str(r.get("latest_date") or "")[:10], _dump(r.get("last_bar_signals") or []),
                 _dump({**r, "_order": i}))
                for i, r in enumerate(results)
            ],
        )
        c.executemany(
            "INSERT OR REPLACE INTO trial_events"
            "(trial_id,ord,symbol,date,kind,side,indicator_id,data_json) VALUES(?,?,?,?,?,?,?,?)",
            [
                (tid, i, e.get("symbol"), str(e.get("date") or "")[:10], e.get("kind"),
                 e.get("side"), e.get("indicator_id"), _dump(e))
                for i, e in enumerate(events)
            ],
        )
        c.execute("INSERT OR REPLACE INTO trial_errors(trial_id,data_json) VALUES(?,?)",
                  (tid, _dump(errs)))
        # 保留最近 MAX_RECORDS 条
        old = c.execute(
            "SELECT id FROM trial_meta ORDER BY created_at DESC LIMIT -1 OFFSET ?",
            (MAX_RECORDS,),
        ).fetchall()
        for row in old:
            _delete_trial_rows(c, row["id"])


def _delete_trial_rows(c: sqlite3.Connection, tid: str):
    for tb in ("trial_results", "trial_events"):
        c.execute(f"DELETE FROM {tb} WHERE trial_id=?", (tid,))
    c.execute("DELETE FROM trial_errors WHERE trial_id=?", (tid,))
    c.execute("DELETE FROM trial_meta WHERE id=?", (tid,))


def _migrate_legacy():
    """一次性把旧版 gzip 存档导入 SQLite，成功后移除旧文件，避免双重存储。"""
    legacy_tids = set()
    for p in HIST_DIR.glob("*.json.gz"):
        name = p.name
        if name.endswith(".results.json.gz"):
            legacy_tids.add(name[:-len(".results.json.gz")])
        elif name.endswith(".events.json.gz"):
            legacy_tids.add(name[:-len(".events.json.gz")])
        elif name.endswith(".errors.json.gz"):
            legacy_tids.add(name[:-len(".errors.json.gz")])
        else:
            legacy_tids.add(name[:-len(".json.gz")])
    c = conn()
    for tid in sorted(legacy_tids):
        if not _id_valid(tid):
            continue
        if c.execute("SELECT 1 FROM trial_meta WHERE id=?", (tid,)).fetchone():
            # 已入库，清理残留旧文件
            for p in HIST_DIR.glob(tid + "*.json.gz"):
                try:
                    p.unlink()
                except OSError:
                    pass
            continue
        meta = next((e for e in _read_index(INDEX_FILE) if e.get("id") == tid), None)
        if not meta:
            continue
        legacy = HIST_DIR / (tid + ".json.gz")
        if legacy.exists():
            rec = _read_gz(legacy) or {}
            results, events, errs = rec.get("results") or [], rec.get("signal_events") or [], rec.get("errors") or []
        else:
            results = _read_ndjson_gz(HIST_DIR / (tid + ".results.json.gz"))
            events = _read_ndjson_gz(HIST_DIR / (tid + ".events.json.gz"))
            errs = _read_gz(HIST_DIR / (tid + ".errors.json.gz")) or []
        _insert_trial(meta, results, events, errs)
        # 校验行数后删除旧文件
        n_res = c.execute("SELECT COUNT(*) FROM trial_results WHERE trial_id=?", (tid,)).fetchone()[0]
        n_ev = c.execute("SELECT COUNT(*) FROM trial_events WHERE trial_id=?", (tid,)).fetchone()[0]
        if n_res == len(results) and n_ev == len(events):
            for p in HIST_DIR.glob(tid + "*.json.gz"):
                try:
                    p.unlink()
                except OSError:
                    pass

    # 迁移回测报告
    for p in BT_DIR.glob("*.json.gz"):
        bid = p.name[:-len(".json.gz")]
        if not _id_valid(bid):
            continue
        if c.execute("SELECT 1 FROM backtest_reports WHERE id=?", (bid,)).fetchone():
            try:
                p.unlink()
            except OSError:
                pass
            continue
        rec = _read_gz(p) or {}
        meta = rec.get("meta") or next((e for e in _read_index(BT_INDEX) if e.get("id") == bid), {})
        with c:
            c.execute("INSERT OR REPLACE INTO backtest_reports(id,ts,meta_json,report_json) VALUES(?,?,?,?)",
                      (bid, meta.get("ts", ""), _dump(meta), _dump(rec.get("report") or {})))
        try:
            p.unlink()
        except OSError:
            pass


def init_db():
    """服务启动即调用：建表、索引、旧存档迁移、WAL 归档。"""
    with _lock:
        c = conn()
        c.executescript(SCHEMA)
        c.commit()
        _migrate_legacy()
        try:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass


def db_stats() -> dict:
    c = conn()
    q = lambda sql: c.execute(sql).fetchone()[0]
    return {
        "db_path": str(DB_PATH),
        "size_mb": round(DB_PATH.stat().st_size / 1048576, 2) if DB_PATH.exists() else 0,
        "trials": q("SELECT COUNT(*) FROM trial_meta"),
        "results": q("SELECT COUNT(*) FROM trial_results"),
        "events": q("SELECT COUNT(*) FROM trial_events"),
        "backtests": q("SELECT COUNT(*) FROM backtest_reports"),
    }


def save_trial(result: dict, *, sink: dict | None = None,
               scope: dict | None = None, tf: str = "D1", bars: int = 730,
               source_hashes: dict | None = None) -> str | None:
    """保存一次试跑结果；失败不影响主流程，返回记录 id。"""
    if not result or not result.get("ok"):
        return None
    try:
        tid, ts = _new_id()
        results = result.get("results") or []
        events = list((sink or {}).get("events") or [])
        inds = result.get("indicators") or []
        main_id = result.get("indicator") or ""
        main_name = next((x.get("name") for x in inds if x.get("id") == main_id), main_id)

        kinds = Counter(e.get("kind") or "信号" for e in events)
        sides = Counter(e.get("side") or "其他" for e in events)
        dates = [str(r.get("latest_date") or "")[:10] for r in results if r.get("latest_date")]
        counts_by_kind = {}
        for e in events:
            iid = e.get("indicator_id") or main_id
            counts_by_kind.setdefault(iid, Counter())[e.get("kind") or "信号"] += 1

        meta = {
            "id": tid,
            "ts": ts,
            "indicator": main_id,
            "indicator_name": main_name,
            "indicators": inds,
            "scope": scope or {},
            "scope_label": (scope or {}).get("label", ""),
            "scope_raw": _trim_meta_scope(scope),
            "tf": tf,
            "bars": bars,
            "requested": result.get("requested", 0),
            "tested": result.get("tested", 0),
            "failed": result.get("failed", 0),
            "n_up": result.get("n_up", 0),
            "n_down": result.get("n_down", 0),
            "avg_long_score": result.get("avg_long_score"),
            "n_latest_signal": result.get("n_latest_signal", 0),
            "n_latest_bottom_div": result.get("n_latest_bottom_div", 0),
            "total_buy": result.get("total_buy", 0),
            "total_sell": result.get("total_sell", 0),
            "total_bottom_div": result.get("total_bottom_div", 0),
            "total_top_div": result.get("total_top_div", 0),
            "n_signals": len(events),
            "signal_counts": dict(kinds),
            "side_counts": dict(sides),
            "signal_counts_by_indicator": {k: dict(v) for k, v in counts_by_kind.items()},
            "latest_date": max(dates) if dates else "",
            "primary_symbol": (result.get("primary") or {}).get("symbol", ""),
            "symbols_preview": [r.get("symbol") for r in results[:12]],
            "source_hashes": source_hashes or {},
        }
        with _lock:
            _insert_trial(meta, results, events, result.get("errors") or [])
        return tid
    except Exception as e:
        print(f"[trial_history] save_trial failed: {e}", flush=True)
        return None


def list_trials(*, indicator: str | None = None, q: str | None = None,
                limit: int = 50) -> dict:
    c = conn()
    rows = c.execute("SELECT meta_json FROM trial_meta ORDER BY created_at DESC").fetchall()
    entries = [_load(r["meta_json"], {}) for r in rows]
    if indicator:
        entries = [e for e in entries
                   if e.get("indicator") == indicator
                   or any(x.get("id") == indicator for x in (e.get("indicators") or []))]
    q = (q or "").strip().lower()
    if q:
        matched = []
        for e in entries:
            hay = " ".join(str(e.get(k) or "") for k in
                           ("indicator", "indicator_name", "scope", "scope_label", "ts", "latest_date"))
            hay += " " + " ".join(str(x.get("name") or "") for x in (e.get("indicators") or []))
            if q in hay.lower():
                matched.append(e)
            elif re.fullmatch(r"\d{4,6}", q):
                # 按代码搜索：SQLite 索引直达，不读事件表
                hit = c.execute(
                    "SELECT 1 FROM trial_results WHERE trial_id=? AND (symbol LIKE ? OR name LIKE ?) LIMIT 1",
                    (e["id"], f"%{q}%", f"%{q}%"),
                ).fetchone()
                if hit:
                    matched.append(e)
        entries = matched
    limit = max(1, min(limit, 200))
    return {"count": len(entries), "max": MAX_RECORDS, "entries": entries[:limit]}


_NUMERIC_SORT_COLS = {
    "current_price", "latest_close", "change_pct", "long_score", "p_effective",
    "p_touch", "p_hold", "nearest_distance_pct", "n_events", "nearest_support",
    "nearest_resistance", "atr_pct", "trend_rank", "last_signal_key",
}
_DIRECT_SORT_COLS = {
    "code": "symbol", "name": "name", "sector": "sector", "kind": "kind",
    "trend_label": "trend_label", "latest_date": "latest_date",
}


def _order_clause(sort_key: str, sort_dir: str) -> str:
    d = "DESC" if sort_dir == "desc" else "ASC"
    if sort_key == "priority" or not sort_key:
        return f"t.ord {d}"
    if sort_key in _DIRECT_SORT_COLS:
        return f"t.{_DIRECT_SORT_COLS[sort_key]} {d}"
    if sort_key in _NUMERIC_SORT_COLS:
        return f"CAST(json_extract(t.data_json,'$.{sort_key}') AS REAL) {d}"
    if re.fullmatch(r"[A-Za-z0-9_]+", sort_key or ""):
        return f"json_extract(t.data_json,'$.{sort_key}') {d}"
    return "t.ord ASC"


def query_results(tid: str, *, page: int = 1, page_size: int = 100,
                  q: str | None = None, sig: str | None = None,
                  sort: str | None = None, direction: str = "asc") -> dict | None:
    """按需查询某次试跑的结果行：筛选/排序/分页全部在 SQLite 完成。"""
    c = conn()
    if not c.execute("SELECT 1 FROM trial_meta WHERE id=?", (tid,)).fetchone():
        return None
    where, args = ["t.trial_id=?"], [tid]
    q = (q or "").strip()
    if q:
        where.append("(t.symbol LIKE ? OR t.name LIKE ? OR t.sector LIKE ?)")
        args += [f"%{q}%"] * 3
    sig = sig or "all"
    if sig == "trend_up":
        where.append("t.trend_label='上涨'")
    elif sig == "has":
        where.append("t.last_signals != '[]'")
    elif sig == "none":
        where.append("t.last_signals = '[]'")
    elif sig != "all":
        where.append("EXISTS (SELECT 1 FROM json_each(t.last_signals) WHERE value=?)")
        args.append(sig)
    wsql = " AND ".join(where)
    total = c.execute(f"SELECT COUNT(*) FROM trial_results t WHERE {wsql}", args).fetchone()[0]
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 100), 10000))
    order = _order_clause(sort or "priority", direction or "asc")
    limit_sql, limit_args = "", []
    if page_size < 10000:
        limit_sql = " LIMIT ? OFFSET ?"
        limit_args = [page_size, (page - 1) * page_size]
    rows = c.execute(
        f"SELECT t.data_json FROM trial_results t WHERE {wsql} ORDER BY {order}{limit_sql}",
        args + limit_args,
    ).fetchall()
    return {"total": total, "page": page, "page_size": page_size,
            "rows": [_load(r["data_json"], {}) for r in rows]}


def get_trial(tid: str, *, include_results: bool = True,
              include_events: bool = True, result_limit: int | None = None,
              event_limit: int | None = None) -> dict | None:
    c = conn()
    m = c.execute("SELECT meta_json FROM trial_meta WHERE id=?", (tid,)).fetchone()
    if not m:
        return None
    meta = _load(m["meta_json"], {})
    results, events, errs = [], [], []
    if include_results:
        sql = "SELECT data_json FROM trial_results WHERE trial_id=? ORDER BY ord"
        args: list = [tid]
        if result_limit:
            sql += " LIMIT ?"
            args.append(result_limit)
        results = [_load(r["data_json"], {}) for r in c.execute(sql, args).fetchall()]
    if include_events:
        sql = "SELECT data_json FROM trial_events WHERE trial_id=? ORDER BY ord"
        args = [tid]
        if event_limit is not None:
            sql += " LIMIT ?"
            args.append(max(0, event_limit))
        events = [_load(r["data_json"], {}) for r in c.execute(sql, args).fetchall()]
    r = c.execute("SELECT data_json FROM trial_errors WHERE trial_id=?", (tid,)).fetchone()
    errs = _load(r["data_json"], []) if r else []
    return {"meta": meta, "results": results, "signal_events": events, "errors": errs}


def delete_trial(tid: str) -> bool:
    if not _id_valid(tid):
        return False
    with _lock:
        c = conn()
        with c:
            cur = c.execute("DELETE FROM trial_meta WHERE id=?", (tid,))
            if not cur.rowcount:
                return False
            c.execute("DELETE FROM trial_results WHERE trial_id=?", (tid,))
            c.execute("DELETE FROM trial_events WHERE trial_id=?", (tid,))
            c.execute("DELETE FROM trial_errors WHERE trial_id=?", (tid,))
        return True


def clear_trials() -> int:
    with _lock:
        c = conn()
        with c:
            n = c.execute("SELECT COUNT(*) FROM trial_meta").fetchone()[0]
            for tb in ("trial_meta", "trial_results", "trial_events", "trial_errors"):
                c.execute(f"DELETE FROM {tb}")
        return n


# ---------------------------------------------------------------------------
# 回测报告存档
# ---------------------------------------------------------------------------
def save_backtest_report(meta: dict, report: dict) -> str | None:
    try:
        bid, ts = _new_id()
        entry = {**meta, "id": bid, "ts": ts}
        c = conn()
        with _lock, c:
            c.execute("INSERT OR REPLACE INTO backtest_reports(id,ts,meta_json,report_json) VALUES(?,?,?,?)",
                      (bid, ts, _dump(entry), _dump(report)))
            old = c.execute("SELECT id FROM backtest_reports ORDER BY ts DESC LIMIT -1 OFFSET ?",
                            (MAX_BACKTESTS,)).fetchall()
            for row in old:
                c.execute("DELETE FROM backtest_reports WHERE id=?", (row["id"],))
        return bid
    except Exception as e:
        print(f"[trial_history] save_backtest_report failed: {e}", flush=True)
        return None


def list_backtests(limit: int = 30) -> dict:
    c = conn()
    rows = c.execute("SELECT meta_json FROM backtest_reports ORDER BY ts DESC LIMIT ?",
                     (max(1, min(limit, 100)),)).fetchall()
    entries = [_load(r["meta_json"], {}) for r in rows]
    return {"count": len(entries), "entries": entries}


def get_backtest(bid: str) -> dict | None:
    c = conn()
    r = c.execute("SELECT meta_json,report_json FROM backtest_reports WHERE id=?", (bid,)).fetchone()
    if not r:
        return None
    return {"meta": _load(r["meta_json"], {}), "report": _load(r["report_json"], {})}


def delete_backtest(bid: str) -> bool:
    if not _id_valid(bid):
        return False
    c = conn()
    with c:
        cur = c.execute("DELETE FROM backtest_reports WHERE id=?", (bid,))
        return bool(cur.rowcount)
