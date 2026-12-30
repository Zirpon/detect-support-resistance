#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成同花顺/申万风格的行业板块树与「股票 → 一级/二级行业」映射。

数据源：新浪财经申万行业板块（稳定、免 key）
  - 申万一级 31 个 + 申万二级 131 个 + 申万三级 336 个
  - 每个二级板块的成分股通过新浪行情节点接口分页拉取

输出：data/industries.json
  {"tree":[{"code","name","count","children":[...]}], "stock_map":{code:[一级,二级]}}
"""
from __future__ import annotations

import inspect
import json
import math
import re
import time
from pathlib import Path

import akshare as ak
import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "industries.json"
COUNT_URL = "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
DATA_URL = "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"


def _board_dict() -> dict:
    mod = inspect.getmodule(ak.stock_classify_sina)
    return mod.stock_classify_board()


def _get(url: str, params: dict, tries: int = 4):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=15,
                             headers={"User-Agent": "Mozilla/5.0", "Referer": "http://vip.stock.finance.sina.com.cn/mkt/"})
            if r.status_code == 200 and r.text.strip():
                return r.json()
        except Exception:
            pass
        time.sleep(0.4 * (i + 1))
    return None


def _node_count(node: str) -> int:
    d = _get(COUNT_URL, {"node": node})
    try:
        return int(d)
    except (TypeError, ValueError):
        return 0


def main() -> int:
    bd = _board_dict()
    l1 = list(zip(bd["申万一级"]["code"], bd["申万一级"]["name"]))
    l2 = list(zip(bd["申万二级"]["code"], bd["申万二级"]["name"]))
    l3 = list(zip(bd["申万三级"]["code"], bd["申万三级"]["name"]))
    l1_by_code = {c.replace("sw1_", ""): n for c, n in l1}
    print(f"申万一级 {len(l1)} · 二级 {len(l2)} · 三级 {len(l3)}", flush=True)

    tree = []
    for code, name in l1:
        num = code.replace("sw1_", "")
        children = [{"code": c, "name": n, "count": _node_count(c)}
                    for c, n in l2 if c.replace("sw2_", "")[:2] + "0000" == num]
        tree.append({"code": code, "name": name,
                     "count": sum(c["count"] for c in children), "children": children})

    stock_map: dict[str, list[str]] = {}
    failed = []
    for i, (node, l2_name) in enumerate(l2, 1):
        num = node.replace("sw2_", "")
        l1_name = l1_by_code.get(num[:2] + "0000", "")
        total = _node_count(node)
        pages = max(1, math.ceil(total / 80))
        got = 0
        for page in range(1, min(pages, 12) + 1):
            rows = _get(DATA_URL, {"page": page, "num": 80, "sort": "symbol",
                                   "asc": 1, "node": node, "symbol": "", "_s_r_a": "init"})
            if not rows:
                break
            for it in rows:
                sym = re.sub(r"^(sh|sz|bj)", "", str(it.get("code") or "")).strip()
                if len(sym) == 6 and sym.isdigit():
                    stock_map[sym] = [l1_name, l2_name]
                    got += 1
            if len(rows) < 80:
                break
        if got == 0:
            failed.append(node)
        if i % 20 == 0:
            print(f"  进度 {i}/{len(l2)} · 已映射 {len(stock_map)} 只", flush=True)
        time.sleep(0.04)

    payload = {"tree": tree, "stock_map": stock_map,
               "l3": [{"code": c, "name": n} for c, n in l3], "failed_l2": failed}
    try:
        OUT.parent.mkdir(exist_ok=True)
    except FileExistsError:
        pass
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"已写入 {OUT} · 股票 {len(stock_map)} 只 · 失败二级 {len(failed)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
