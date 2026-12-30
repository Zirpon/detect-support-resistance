#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载同花顺官方金融数据服务（HiThink Finance）的 Market Dumps Parquet 文件。

先去 https://fuyao.aicubes.cn/admin/ 用同花顺账号登录并创建 API Key，
然后设置环境变量（不要写进代码或提交到 Git）：

    export HITHINK_FINANCE_API_KEY='你的key'
    python scripts/download_hithink_dump.py daily-k -o /tmp/a_share_daily_k_full.parquet
    python scripts/download_hithink_dump.py daily-k-10d -o /tmp/a_share_daily_k_10d.parquet
    python scripts/download_hithink_dump.py adjustment-factors -o /tmp/adj_factors_events.parquet

预签名下载链接有效期约 5 分钟，本脚本拿到后立刻下载，且不会把链接打印到屏幕或日志。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from direct_http import direct_open  # noqa: E402

BASE_URL = "https://fuyao.aicubes.cn"

ENDPOINTS = {
    "daily-k": "/api/dump/market-dumps/daily-k/download-url",
    "daily-k-10d": "/api/dump/market-dumps/daily-k-10d/download-url",
    "adjustment-factors": "/api/dump/market-dumps/adjustment-factors/download-url",
}


def _signed_url(kind: str, api_key: str) -> str:
    req = urllib.request.Request(
        BASE_URL + ENDPOINTS[kind],
        headers={"X-api-key": api_key},
        method="GET",
    )
    try:
        with direct_open(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"签名接口 HTTP {exc.code}: {body[:500]}") from exc

    code = payload.get("code")
    if code != 0:
        raise RuntimeError(
            f"签名失败 code={code}, message={payload.get('message')}, "
            f"request_id={payload.get('request_id')}"
        )
    url = (payload.get("data") or {}).get("presigned_url")
    if not url:
        raise RuntimeError("响应中缺少 data.presigned_url")
    return url


def _download(url: str, out_path: str) -> None:
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp_path = out_path + ".part"

    req = urllib.request.Request(url, method="GET")
    try:
        with direct_open(req, timeout=900) as resp, open(tmp_path, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if total:
                    print(f"\r下载中: {done / total:6.1%}", end="", flush=True)
        print()
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=sorted(ENDPOINTS), help="要下载的 dump 类型")
    ap.add_argument("-o", "--output", required=True, help="本地保存路径（.parquet）")
    ap.add_argument("--api-key-env", default="HITHINK_FINANCE_API_KEY",
                    help="存放 API Key 的环境变量名")
    args = ap.parse_args()

    api_key = os.environ.get(args.api_key_env)
    if not api_key:
        print(f"缺少环境变量 {args.api_key_env}，请先导出 API Key。", file=sys.stderr)
        print("创建地址: https://fuyao.aicubes.cn/admin/", file=sys.stderr)
        return 2

    print(f"正在签发 {args.kind} 下载链接 ...")
    url = _signed_url(args.kind, api_key)
    print(f"下载到: {os.path.abspath(args.output)}")
    _download(url, args.output)
    size = os.path.getsize(args.output)
    print(f"完成: {args.output} ({size / 1024 / 1024:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
