#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""品种类型（股票 / ETF / LOF）与所属板块（申万一级 / 二级）分类。

ETF/LOF 不归属行业板块，统一显示 "-"。
板块数据来自 data/industries.json（新浪申万行业映射，见 scripts/build_industries.py）。
"""
from __future__ import annotations

import json
import os
import threading
from typing import Dict, List, Optional, Tuple

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_INDUSTRIES_FILE = os.path.join(_BASE, "data", "industries.json")
_NO_SECTOR = "-"

_cache: Dict[str, object] = {"mtime": None, "map": {}, "l1": [], "l2": []}
_lock = threading.Lock()


def asset_type(symbol: str) -> str:
    """按交易所代码段判定品种类型：股票 / ETF / LOF。"""
    s = str(symbol or "").strip()
    if s.startswith(("51", "52", "56", "58", "158", "159")):
        return "ETF"
    if s.startswith(("16", "17", "501", "502", "506")):
        return "LOF"
    return "股票"


def _load_map() -> Tuple[Dict[str, List[str]], List[str], List[str]]:
    try:
        mtime = os.path.getmtime(_INDUSTRIES_FILE)
    except OSError:
        return _cache["map"], _cache["l1"], _cache["l2"]
    with _lock:
        if _cache["mtime"] != mtime:
            try:
                with open(_INDUSTRIES_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                sm = data.get("stock_map") or {}
                l1 = sorted({v[0] for v in sm.values() if v and v[0]})
                l2 = sorted({v[1] for v in sm.values() if len(v) > 1 and v[1]})
                _cache.update({"mtime": mtime, "map": sm, "l1": l1, "l2": l2})
            except (OSError, ValueError):
                pass
    return _cache["map"], _cache["l1"], _cache["l2"]


def industry_parts(symbol: str) -> Tuple[str, str, str]:
    """返回 (display, industry_l1, industry_l2)；ETF/LOF 一律 '-'。"""
    if asset_type(symbol) != "股票":
        return _NO_SECTOR, _NO_SECTOR, _NO_SECTOR
    sm, _, _ = _load_map()
    parts = sm.get(str(symbol or "").strip())
    if not parts:
        return _NO_SECTOR, _NO_SECTOR, _NO_SECTOR
    l1 = str(parts[0] or "").strip() or _NO_SECTOR
    l2 = str(parts[1] or "").strip() if len(parts) > 1 else ""
    l2 = l2 or _NO_SECTOR
    if l1 != _NO_SECTOR and l2 != _NO_SECTOR and l1 != l2:
        disp = f"{l1} / {l2}"
    else:
        disp = l1 if l1 != _NO_SECTOR else l2
    return disp, l1, l2


def industry_options() -> dict:
    """返回前端下拉/补全用的板块清单。"""
    _, l1, l2 = _load_map()
    return {"l1": l1, "l2": l2, "all": l1 + [x for x in l2 if x not in l1]}


def annotate(row: dict) -> dict:
    """就地补齐品种类型与板块字段，方便写快照和实时合并共用。"""
    sym = str(row.get("symbol") or "")
    disp, l1, l2 = industry_parts(sym)
    row["asset_type"] = asset_type(sym)
    row["industry"] = disp
    row["industry_l1"] = l1
    row["industry_l2"] = l2
    return row
