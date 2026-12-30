#!/usr/bin/env python3
"""
从同花顺官方标的目录拉取全量 A 股「代码 → 名称」映射，
写入 data/stock_names.json，供 Web 界面展示股票中文名。

用法：
    export HITHINK_FINANCE_API_KEY='你的key'
    python scripts/update_stock_names.py

API Key 只从环境变量读取，不写入代码或产物。
"""
import json
import os
import sys
import urllib.parse
import urllib.request

BASE = "https://fuyao.aicubes.cn/api/meta/tickers/list"
OUT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "stock_names.json",
)
PAGE = 10000


def main():
    key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if not key:
        print("请设置环境变量 HITHINK_FINANCE_API_KEY", file=sys.stderr)
        sys.exit(1)

    names = {}
    offset = 0
    while True:
        url = BASE + "?" + urllib.parse.urlencode({
            "asset_type": "a-share", "limit": PAGE, "offset": offset,
        })
        req = urllib.request.Request(url, headers={"X-api-key": key})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("code") != 0:
            print(f"接口返回错误: {payload.get('message')}", file=sys.stderr)
            sys.exit(1)
        items = (payload.get("data") or {}).get("item", [])
        for it in items:
            t, n = it.get("ticker"), it.get("name")
            if t and n:
                names[t] = n
        print(f"offset={offset} 拉取 {len(items)} 条，累计 {len(names)}", file=sys.stderr)
        if len(items) < PAGE:
            break
        offset += PAGE

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(names, f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    print(f"已写入 {OUT}，共 {len(names)} 条")


if __name__ == "__main__":
    main()
