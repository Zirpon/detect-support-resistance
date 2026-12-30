#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全品种汇总快照（SQLite 持久化 + 预排序序列表 + 全量历史留存）。

为什么需要它
------------
旧流程每次打开网页都要读 /api/history/latest 里的 4.3MB 全量 JSON，
前端再对 7638 行做排序/筛选/分页；主力净流入更是只按当前页临时请求，
导致大量 "—" 与明显卡顿。

新流程：
  * 每日收盘汇总（或手动全量扫描）一次算完所有指标 + 全市场资金流，
    写入 data/scan_snapshot.db，**每份快照全量永久保留**（不再只留 3 份）；
  * 同时为每个排序字段 × 升/降序预生成完整排序序列表；
  * 网页打开、切换排序、输入筛选、翻页全部由 SQLite 服务端完成，
    只返回当前页 100 行，通常 < 10ms；
  * 历史快照可按 snap_id 任意回看，口径与当时完全一致（含当时的主力净流入/净占比）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import zlib
from datetime import datetime
from typing import Dict, List, Optional

from src import asset_classify

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(_BASE, "data", "scan_snapshot.db")
_WRITE_LOCK = threading.RLock()
_MIGRATED = False

# 排序字段 → SQL 列（与 app.py SORT_FIELDS、前端 sortSel 保持一致）
SORT_COLUMNS: Dict[str, str] = {
    "long": "long_score",
    "p_effective": "p_effective",
    "p_touch": "p_touch",
    "p_hold": "p_hold",
    "change_pct": "change_pct",
    "main_net": "main_net",
    "main_pct": "main_pct",
    "trend": "trend_rank",
    "nearest_dist": "nearest_dist_abs",
    "n_events": "n_events",
    "symbol": "symbol",
    "industry": "industry",
}

_NUM_COLS = (
    "current_price", "change_pct", "long_score", "p_effective", "p_touch",
    "p_hold", "edge_score", "n_events", "width_atr", "nearest_distance_pct",
    "nearest_distance_atr", "nearest_dist_abs", "nearest_support",
    "nearest_support_dist_pct", "nearest_resistance",
    "nearest_resistance_dist_pct", "trend_rank", "atr_pct", "data_bars",
    "n_zones", "main_net", "main_pct", "xl", "l", "m", "s", "amount", "vwap",
)
_TXT_COLS = (
    "name", "tf", "nearest_zone_type", "trend_label", "direction",
    "adjust_source", "flow_src", "flow_ts",
    "asset_type", "industry", "industry_l1", "industry_l2",
)
EXTRA_COLS = ("asset_type", "industry", "industry_l1", "industry_l2")
FLOW_COLS = ("main_net", "main_pct", "xl", "l", "m", "s", "amount", "vwap", "flow_src", "flow_ts")

# 自定义条件筛选白名单：前端字段 -> (SQL 列, 类型, 中文名, 值单位说明)
# 金额类字段存储单位为「元」，概率类字段存储为 0~1（前端按百分比输入后换算）
FILTER_FIELDS: Dict[str, tuple] = {
    "main_net": ("main_net", "num", "主力净流入", "元，支持 1.5亿 / 5000万"),
    "main_pct": ("main_pct", "num", "主力净占比", "%"),
    "xl": ("xl", "num", "超大单净流入", "元"),
    "l": ("l", "num", "大单净流入", "元"),
    "amount": ("amount", "num", "成交额", "元"),
    "vwap": ("vwap", "num", "主力成本(VWAP)", "元"),
    "p_touch": ("p_touch", "num", "触及概率", "0~1，界面按 % 输入"),
    "p_hold": ("p_hold", "num", "守住概率", "0~1，界面按 % 输入"),
    "p_effective": ("p_effective", "num", "有效概率", "0~1，界面按 % 输入"),
    "change_pct": ("change_pct", "num", "当日涨跌幅", "%"),
    "long_score": ("long_score", "num", "做多适宜度", "分"),
    "current_price": ("current_price", "num", "现价", "元"),
    "nearest_dist": ("nearest_dist_abs", "num", "距关键位(绝对值)", "%"),
    "nearest_distance_pct": ("nearest_distance_pct", "num", "距关键位(带符号)", "%"),
    "n_events": ("n_events", "num", "历史被测试次数", "次"),
    "trend_label": ("trend_label", "text", "趋势", "上涨 / 震荡 / 下跌"),
    "flow_src": ("flow_src", "text", "资金流来源", ""),
    "asset_type": ("asset_type", "text", "品种类型", "股票 / ETF / LOF"),
    "industry": ("industry", "text", "所属板块", "如 电子 / 半导体，支持包含"),
    "industry_l1": ("industry_l1", "text", "申万一级板块", "如 电子 / 电力设备"),
    "industry_l2": ("industry_l2", "text", "申万二级板块", "如 半导体 / 电池"),
}
FILTER_OPS = {">=": ">=", "<=": "<=", ">": ">", "<": "<", "=": "=", "!=": "!=", "contains": "LIKE"}
MAX_FILTERS = 12


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _migrate(conn: sqlite3.Connection):
    """兼容旧库：补齐板块/类型列、压缩 payload 为 BLOB、删除未使用的索引。"""
    global _MIGRATED
    if _MIGRATED:
        return
    info = {r["name"]: dict(r) for r in conn.execute("PRAGMA table_info(snap_rows)")}
    mcols = {r["name"] for r in conn.execute("PRAGMA table_info(snap_meta)")}
    for c in ("n_stock", "n_etf", "n_lof"):
        if c not in mcols:
            conn.execute(f"ALTER TABLE snap_meta ADD COLUMN {c} INTEGER DEFAULT 0")
    conn.execute("DROP INDEX IF EXISTS idx_snap_order_sym")
    need_rebuild = (not all(c in info for c in EXTRA_COLS)
                    or bool(info.get("payload", {}).get("notnull"))
                    or info.get("payload", {}).get("type") != "BLOB")
    if need_rebuild:
        # 一次性重建 snap_rows：payload 改为可空 BLOB（zlib 压缩 JSON），补齐板块/类型列
        conn.execute("ALTER TABLE snap_rows RENAME TO snap_rows_old")
        conn.executescript("""
        CREATE TABLE snap_rows (
            snap_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            payload BLOB,
            current_price REAL, change_pct REAL, long_score REAL,
            p_effective REAL, p_touch REAL, p_hold REAL, edge_score REAL,
            n_events INTEGER, width_atr REAL,
            nearest_distance_pct REAL, nearest_distance_atr REAL,
            nearest_dist_abs REAL, nearest_support REAL,
            nearest_support_dist_pct REAL, nearest_resistance REAL,
            nearest_resistance_dist_pct REAL,
            trend_rank INTEGER, atr_pct REAL, data_bars INTEGER, n_zones INTEGER,
            main_net REAL, main_pct REAL, xl REAL, l REAL, m REAL, s REAL,
            amount REAL, vwap REAL,
            name TEXT, tf TEXT, nearest_zone_type TEXT, trend_label TEXT,
            direction TEXT, adjust_source TEXT, flow_src TEXT, flow_ts TEXT,
            asset_type TEXT, industry TEXT, industry_l1 TEXT, industry_l2 TEXT,
            PRIMARY KEY (snap_id, symbol)
        );
        """)
        base_cols = [r[1] for r in conn.execute("PRAGMA table_info(snap_rows_old)")
                     if r[1] != "payload"]
        src = conn.execute(
            f"SELECT snap_id,symbol,payload,{','.join(base_cols)} FROM snap_rows_old").fetchall()
        batch = []
        for row in src:
            d = _decode_payload(row[2])
            asset_classify.annotate(d)
            z = zlib.compress(
                json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)
            vals = [row[0], row[1], z]
            for col in base_cols:
                if col in EXTRA_COLS:
                    vals.append(d.get(col))
                else:
                    vals.append(row[3 + base_cols.index(col)])
            batch.append(tuple(vals))
        cols_sql = ",".join(["snap_id", "symbol", "payload"] + base_cols)
        conn.executemany(
            f"INSERT INTO snap_rows({cols_sql}) VALUES ({','.join('?' for _ in batch[0])})", batch)
        conn.execute("DROP TABLE snap_rows_old")
        conn.commit()
    # 回填板块/类型列（旧库或迁移时未写入的情况）
    if conn.execute("SELECT 1 FROM snap_rows WHERE asset_type IS NULL LIMIT 1").fetchone():
        rows = conn.execute("SELECT snap_id,symbol,payload FROM snap_rows").fetchall()
        batch = []
        for r in rows:
            d = _decode_payload(r["payload"])
            asset_classify.annotate(d)
            batch.append((d["asset_type"], d["industry"], d["industry_l1"], d["industry_l2"],
                          zlib.compress(json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6),
                          r["snap_id"], r["symbol"]))
        conn.executemany(
            """UPDATE snap_rows SET asset_type=?,industry=?,industry_l1=?,industry_l2=?,payload=?
               WHERE snap_id=? AND symbol=?""", batch)
        conn.commit()
        # 刷新旧快照的元信息统计与预排序序列表（加入 industry 排序键）
        for (sid,) in conn.execute("SELECT id FROM snap_meta").fetchall():
            _refresh_meta_counts(conn, sid)
            all_rows = [_decode_payload(r["payload"]) for r in conn.execute(
                "SELECT payload FROM snap_rows WHERE snap_id=?", (sid,))]
            _rebuild_order(conn, sid, all_rows)
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_rows_name ON snap_rows(snap_id, name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_rows_industry ON snap_rows(snap_id, industry_l1, industry_l2)")
    conn.commit()
    _MIGRATED = True


def init_db():
    with _WRITE_LOCK:
        conn = _connect()
        try:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS snap_meta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                date TEXT NOT NULL,
                tf TEXT,
                window INTEGER,
                n_zones INTEGER,
                direction TEXT,
                total INTEGER,
                analyzed INTEGER,
                failed INTEGER,
                n_up INTEGER,
                n_down INTEGER,
                source TEXT,
                moneyflow_ts TEXT,
                moneyflow_count INTEGER DEFAULT 0,
                version INTEGER DEFAULT 1,
                n_stock INTEGER DEFAULT 0,
                n_etf INTEGER DEFAULT 0,
                n_lof INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS snap_rows (
                snap_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                payload BLOB,
                current_price REAL, change_pct REAL, long_score REAL,
                p_effective REAL, p_touch REAL, p_hold REAL, edge_score REAL,
                n_events INTEGER, width_atr REAL,
                nearest_distance_pct REAL, nearest_distance_atr REAL,
                nearest_dist_abs REAL, nearest_support REAL,
                nearest_support_dist_pct REAL, nearest_resistance REAL,
                nearest_resistance_dist_pct REAL,
                trend_rank INTEGER, atr_pct REAL, data_bars INTEGER, n_zones INTEGER,
                main_net REAL, main_pct REAL, xl REAL, l REAL, m REAL, s REAL,
                amount REAL, vwap REAL,
                name TEXT, tf TEXT, nearest_zone_type TEXT, trend_label TEXT,
                direction TEXT, adjust_source TEXT, flow_src TEXT, flow_ts TEXT,
                asset_type TEXT, industry TEXT, industry_l1 TEXT, industry_l2 TEXT,
                PRIMARY KEY (snap_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS snap_order (
                snap_id INTEGER NOT NULL,
                sort_key TEXT NOT NULL,
                desc INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                PRIMARY KEY (snap_id, sort_key, desc, rank)
            );
            """)
            conn.commit()
            _migrate(conn)
        finally:
            conn.close()


def _decode_payload(v) -> dict:
    if v is None:
        return {}
    if isinstance(v, (bytes, bytearray, memoryview)):
        try:
            return json.loads(zlib.decompress(bytes(v)).decode("utf-8"))
        except (zlib.error, ValueError, UnicodeDecodeError):
            return {}
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return {}


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _row_values(snap_id: int, row: dict) -> tuple:
    r = dict(row)
    d = r.get("nearest_distance_pct")
    r["nearest_dist_abs"] = abs(float(d)) if d is not None else None
    asset_classify.annotate(r)
    payload = zlib.compress(
        json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)
    cols = ["snap_id", "symbol", "payload"] + list(_NUM_COLS) + list(_TXT_COLS)
    vals = [snap_id, str(r.get("symbol") or ""), payload]
    for c in _NUM_COLS:
        v = _num(r.get(c))
        if v is not None and c in ("n_events", "data_bars", "n_zones"):
            v = int(v)
        vals.append(v)
    for c in _TXT_COLS:
        v = r.get(c)
        vals.append(None if v is None else str(v))
    return tuple(vals)


def parse_filters(raw) -> tuple:
    """解析并校验前端自定义条件，返回 (参数化条件列表, 可读 WHERE 子句)。

    所有字段名和运算符均来自白名单，值一律通过 SQL 参数绑定，杜绝注入。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return [], ""
    if not isinstance(raw, list):
        return [], ""
    conds = []
    for item in raw[:MAX_FILTERS]:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or "").strip()
        op = str(item.get("op") or "").strip()
        if field not in FILTER_FIELDS or op not in FILTER_OPS:
            continue
        col, ftype, _, _ = FILTER_FIELDS[field]
        raw_val = item.get("value")
        if ftype == "num":
            val = _num(raw_val)
            if val is None:
                continue
            conds.append({"field": field, "col": col, "op": op,
                          "value": val, "raw": raw_val})
        else:
            val = str(raw_val or "").strip()
            if not val:
                continue
            eff_op = "contains" if op == "contains" else op
            conds.append({"field": field, "col": col, "op": eff_op,
                          "value": f"%{val}%" if eff_op == "contains" else val,
                          "raw": val})
    where = " AND ".join(f"{c['col']} {FILTER_OPS.get(c['op'], c['op'])} ?" for c in conds)
    return conds, ("WHERE " + where) if where else ""


def _sort_key_fn(col: str, desc: bool):
    class _DescStr:
        __slots__ = ("v",)
        def __init__(self, v): self.v = v
        def __lt__(self, other): return self.v > other.v

    def k(r):
        v = r.get(col)
        if v is None:
            return (1, "", "")
        if isinstance(v, str):
            return (0, _DescStr(v) if desc else v, str(r.get("symbol") or ""))
        # 空值恒置底，与预排序口径一致
        return (0, -float(v) if desc else float(v), str(r.get("symbol") or ""))
    return k


def _sorted_symbols(rows: List[dict], key: str, desc: bool) -> List[str]:
    col = SORT_COLUMNS.get(key, "long_score")
    return [str(r["symbol"]) for r in sorted(rows, key=_sort_key_fn(col, desc))]


def _rebuild_order(conn: sqlite3.Connection, snap_id: int, rows: List[dict]):
    conn.execute("DELETE FROM snap_order WHERE snap_id=?", (snap_id,))
    data = []
    for key in SORT_COLUMNS:
        for desc in (1, 0):
            syms = _sorted_symbols(rows, key, bool(desc))
            for rank, sym in enumerate(syms, 1):
                data.append((snap_id, key, desc, rank, sym))
    conn.executemany(
        "INSERT INTO snap_order(snap_id,sort_key,desc,rank,symbol) VALUES (?,?,?,?,?)",
        data)


def _refresh_meta_counts(conn: sqlite3.Connection, snap_id: int):
    rows = conn.execute(
        "SELECT asset_type, COUNT(*) FROM snap_rows WHERE snap_id=? GROUP BY asset_type",
        (snap_id,)).fetchall()
    counts = {r["asset_type"]: r[1] for r in rows}
    conn.execute(
        "UPDATE snap_meta SET n_stock=?,n_etf=?,n_lof=? WHERE id=?",
        (counts.get("股票", 0), counts.get("ETF", 0), counts.get("LOF", 0), snap_id))


def write_snapshot(payload: dict, source: str = "manual",
                   moneyflow: Optional[Dict[str, dict]] = None) -> int:
    """写入一份完整快照并生成全部预排序序列表；返回 snap_id。

    所有历史快照永久保留，不再裁剪旧记录。
    """
    s = payload.get("summary") or {}
    rows = list(payload.get("rows") or [])
    if moneyflow:
        for r in rows:
            fl = moneyflow.get(str(r.get("symbol") or ""))
            if fl:
                for c in FLOW_COLS:
                    if c in fl:
                        r[c] = fl[c]
                    elif c == "flow_src" and fl.get("src"):
                        r[c] = fl["src"]   # 兼容旧版兜底只带 src 的情况
                    elif c == "flow_ts" and fl.get("ts"):
                        r[c] = datetime.fromtimestamp(fl["ts"]).strftime("%Y-%m-%d %H:%M:%S")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mfts = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if moneyflow else None
    cols = ["snap_id", "symbol", "payload"] + list(_NUM_COLS) + list(_TXT_COLS)
    sql = ("INSERT OR REPLACE INTO snap_rows(" + ",".join(cols) + ") VALUES ("
           + ",".join("?" for _ in cols) + ")")
    init_db()
    with _WRITE_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                """INSERT INTO snap_meta(ts,date,tf,window,n_zones,direction,total,
                   analyzed,failed,n_up,n_down,source,moneyflow_ts,moneyflow_count)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ts, ts[:10], s.get("tf"), s.get("window"), s.get("n_zones"),
                 s.get("direction"), s.get("total", len(rows)), len(rows),
                 s.get("failed", 0), s.get("n_up"), s.get("n_down"), source,
                 mfts, len(moneyflow or {})))
            snap_id = int(cur.lastrowid)
            conn.executemany(sql, [_row_values(snap_id, r) for r in rows])
            _rebuild_order(conn, snap_id, rows)
            _refresh_meta_counts(conn, snap_id)
            conn.commit()
            return snap_id
        finally:
            conn.close()


def update_moneyflow(flows: Dict[str, dict], snap_id: Optional[int] = None) -> int:
    """增量刷新当前快照的资金流列，并重建预排序序列表。"""
    if not flows:
        return 0
    init_db()
    with _WRITE_LOCK:
        conn = _connect()
        try:
            if snap_id is None:
                row = conn.execute("SELECT id FROM snap_meta ORDER BY id DESC LIMIT 1").fetchone()
                if not row:
                    return 0
                snap_id = int(row["id"])
            existing = {
                r["symbol"]: _decode_payload(r["payload"])
                for r in conn.execute("SELECT symbol,payload FROM snap_rows WHERE snap_id=?", (snap_id,))
            }
            updates = []
            set_sql = ",".join(f"{c}=?" for c in FLOW_COLS)
            for code, fl in flows.items():
                if code not in existing:
                    continue
                row = existing[code]
                for c in FLOW_COLS:
                    if c in fl:
                        row[c] = fl[c]
                    elif c == "flow_src" and fl.get("src"):
                        row[c] = fl["src"]   # 兼容旧版兜底只带 src 的情况
                    elif c == "flow_ts" and fl.get("ts"):
                        row[c] = datetime.fromtimestamp(fl["ts"]).strftime("%Y-%m-%d %H:%M:%S")
                vals = [row.get(c) for c in FLOW_COLS] + [
                    zlib.compress(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6),
                    snap_id, code]
                updates.append(tuple(vals))
            if not updates:
                return 0
            conn.executemany(
                f"UPDATE snap_rows SET {set_sql},payload=? WHERE snap_id=? AND symbol=?",
                updates)
            # 重建预排序（main_net / main_pct 依赖资金流）
            rows = [_decode_payload(r["payload"]) for r in conn.execute(
                "SELECT payload FROM snap_rows WHERE snap_id=?", (snap_id,))]
            _rebuild_order(conn, snap_id, rows)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "UPDATE snap_meta SET moneyflow_ts=?,moneyflow_count=? WHERE id=?",
                (ts, len(updates), snap_id))
            conn.commit()
            return len(updates)
        finally:
            conn.close()


def symbols(snap_id: Optional[int] = None) -> List[str]:
    if snap_id is None:
        snap_id = get_latest_id()
    if snap_id is None:
        return []
    conn = _connect()
    try:
        return [r[0] for r in conn.execute(
            "SELECT symbol FROM snap_rows WHERE snap_id=? ORDER BY symbol", (snap_id,))]
    finally:
        conn.close()


def get_snapshot_rows(snap_id: Optional[int] = None) -> List[dict]:
    """读取指定快照的全部行（已解码），供实时监控合并与历史导出使用。"""
    init_db()
    if snap_id is None:
        snap_id = get_latest_id()
    if snap_id is None:
        return []
    conn = _connect()
    try:
        return [_decode_payload(r["payload"]) for r in conn.execute(
            "SELECT payload FROM snap_rows WHERE snap_id=?", (snap_id,))]
    finally:
        conn.close()


def get_latest_id() -> Optional[int]:
    conn = _connect()
    try:
        row = conn.execute("SELECT id FROM snap_meta ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"]) if row else None
    finally:
        conn.close()


def list_history(limit: int = 200, offset: int = 0, q: str = "") -> List[dict]:
    """按时间倒序列出全部全盘扫描快照（永久保留）。"""
    init_db()
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    q = (q or "").strip()
    conn = _connect()
    try:
        where, args = "", []
        if q:
            where = "WHERE (ts LIKE ? OR date LIKE ? OR source LIKE ? OR CAST(id AS TEXT)=?)"
            like = f"%{q}%"
            args = [like, like, like, q]
        rows = conn.execute(
            f"SELECT * FROM snap_meta {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            args + [limit, offset]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def history_count(q: str = "") -> int:
    init_db()
    q = (q or "").strip()
    conn = _connect()
    try:
        if q:
            like = f"%{q}%"
            return int(conn.execute(
                "SELECT COUNT(*) FROM snap_meta WHERE ts LIKE ? OR date LIKE ? OR source LIKE ? OR CAST(id AS TEXT)=?",
                (like, like, like, q)).fetchone()[0])
        return int(conn.execute("SELECT COUNT(*) FROM snap_meta").fetchone()[0])
    finally:
        conn.close()


def filter_rows_py(rows: List[dict], q: str = "", conds=None) -> List[dict]:
    """Python 侧筛选，语义与 SQL 侧保持一致（供实时监控模式使用）。"""
    q = (q or "").strip().lower()
    conds = conds or []
    out = []
    for r in rows:
        if q:
            hay = " ".join(str(r.get(k) or "") for k in
                           ("symbol", "name", "trend_label", "industry", "asset_type")).lower()
            if q not in hay:
                continue
        ok = True
        for c in conds:
            v = r.get(c["col"])
            op = c["op"]
            if op == "LIKE":
                needle = str(c["value"]).strip("%")
                if needle.lower() not in str(v or "").lower():
                    ok = False
                    break
            elif v is None:
                ok = False
                break
            elif op in (">=", "<=", ">", "<", "=", "!="):
                a, b = v, c["value"]
                if c["field"] in FILTER_FIELDS and FILTER_FIELDS[c["field"]][1] == "num":
                    try:
                        a, b = float(a), float(b)
                    except (TypeError, ValueError):
                        ok = False
                        break
                else:
                    a, b = str(a), str(b)
                if not ({"==": a == b, "=": a == b, "!=": a != b,
                         ">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}.get(op, True)):
                    ok = False
                    break
        if ok:
            out.append(r)
    return out


def sort_rows_py(rows: List[dict], key: str = "long", desc: bool = True) -> List[dict]:
    col = SORT_COLUMNS.get(key, "long_score")
    return sorted(rows, key=_sort_key_fn(col, desc))


def query_page(sort_key: str = "long", desc: bool = True, page: int = 1,
               page_size: int = 100, q: str = "", filters=None,
               snap_id: Optional[int] = None) -> dict:
    """服务端分页/排序/筛选：无筛选走预排序序列表，有筛选走参数化 SQL + 轻量排序。"""
    init_db()
    conn = _connect()
    try:
        meta = (conn.execute("SELECT * FROM snap_meta WHERE id=?", (int(snap_id),)).fetchone()
                if snap_id is not None else
                conn.execute("SELECT * FROM snap_meta ORDER BY id DESC LIMIT 1").fetchone())
        if not meta:
            return {"ready": False, "rows": [], "summary": None, "total_filtered": 0}
        snap_id = int(meta["id"])
        m = dict(meta)
        key = sort_key if sort_key in SORT_COLUMNS else "long"
        d = 1 if desc else 0
        size = max(10, min(int(page_size or 100), 500))
        q = (q or "").strip().lower()
        page = max(1, int(page or 1))
        conds, where_sql = parse_filters(filters)

        if q or conds:
            where = "snap_id=?"
            args = [snap_id]
            if q:
                like = f"%{q}%"
                where += (" AND (LOWER(symbol) LIKE ? OR LOWER(name) LIKE ?"
                          " OR LOWER(trend_label) LIKE ? OR LOWER(industry) LIKE ?"
                          " OR LOWER(asset_type) LIKE ?)")
                args.extend([like, like, like, like, like])
            for c in conds:
                where += f" AND {c['col']} {FILTER_OPS.get(c['op'], c['op'])} ?"
                args.append(c["value"])
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM snap_rows WHERE {where}", args).fetchone()[0])
            pages = max(1, (total + size - 1) // size)
            page = min(page, pages)
            col = SORT_COLUMNS[key]
            order = ("(symbol IS NULL), symbol " + ("DESC" if desc else "ASC")
                     if col == "symbol" else
                     f"({col} IS NULL), {col} " + ("DESC" if desc else "ASC")
                     + ", symbol ASC")
            rows = [_decode_payload(r["payload"]) for r in conn.execute(
                f"SELECT payload FROM snap_rows WHERE {where} ORDER BY {order}"
                " LIMIT ? OFFSET ?", args + [size, (page - 1) * size])]
        else:
            total = int(m.get("analyzed") or 0)
            pages = max(1, (total + size - 1) // size)
            page = min(page, pages)
            start = (page - 1) * size
            rows = [_decode_payload(r["payload"]) for r in conn.execute(
                """SELECT r.payload FROM snap_order o
                   JOIN snap_rows r ON r.snap_id=o.snap_id AND r.symbol=o.symbol
                   WHERE o.snap_id=? AND o.sort_key=? AND o.desc=?
                     AND o.rank BETWEEN ? AND ?
                   ORDER BY o.rank""",
                (snap_id, key, d, start + 1, start + size))]

        summary = {
            "total": m.get("total"), "analyzed": m.get("analyzed"),
            "failed": m.get("failed"), "n_up": m.get("n_up"), "n_down": m.get("n_down"),
            "tf": m.get("tf"), "direction": m.get("direction"),
            "sort_by": key, "sort_desc": bool(desc), "source": m.get("source"),
            "snapshot_ts": m.get("ts"), "moneyflow_ts": m.get("moneyflow_ts"),
            "moneyflow_count": m.get("moneyflow_count"),
            "n_stock": m.get("n_stock"), "n_etf": m.get("n_etf"), "n_lof": m.get("n_lof"),
            "snap_id": snap_id,
        }
        return {
            "ready": True, "snap_id": snap_id, "summary": summary,
            "rows": rows, "total_filtered": total, "page": page, "pages": pages,
            "page_size": size, "sort_by": key, "sort_desc": bool(desc),
            "q": q, "filters": conds, "where_sql": where_sql,
        }
    finally:
        conn.close()


def stats() -> dict:
    """诊断用：当前快照各关键列缺失率与历史快照总数。"""
    init_db()
    conn = _connect()
    try:
        meta = conn.execute("SELECT * FROM snap_meta ORDER BY id DESC LIMIT 1").fetchone()
        if not meta:
            return {"ready": False}
        sid = int(meta["id"])
        n = conn.execute("SELECT COUNT(*) FROM snap_rows WHERE snap_id=?", (sid,)).fetchone()[0]
        missing = {}
        for c in ("main_net", "main_pct", "p_touch", "p_hold", "nearest_distance_pct",
                  "nearest_support", "n_events", "long_score", "industry"):
            missing[c] = conn.execute(
                f"SELECT COUNT(*) FROM snap_rows WHERE snap_id=? AND {c} IS NULL", (sid,)).fetchone()[0]
        total_snaps = conn.execute("SELECT COUNT(*) FROM snap_meta").fetchone()[0]
        try:
            db_mb = round(os.path.getsize(DB_PATH) / 1048576.0, 1)
        except OSError:
            db_mb = None
        return {"ready": True, "snap_id": sid, "ts": meta["ts"], "rows": n,
                "moneyflow_ts": meta["moneyflow_ts"], "moneyflow_count": meta["moneyflow_count"],
                "missing": missing, "snapshots": total_snaps, "db_mb": db_mb}
    finally:
        conn.close()
