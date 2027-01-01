#!/usr/bin/env python3
"""云端沙箱增量同步工具（类似热更新补丁）。

通过带令牌的 HTTP 通道与沙箱双向通信：
  status            查看本地 / 云端文件统计与差异摘要
  diff [--md5]      列出新增 / 修改 / 删除的文件（--md5 做深度校验）
  patch --apply     只上传差异文件（分卷 ≤12MB，大文件走 8MB 分块）
                    --delete 同步删除云端多余文件
                    --reload 查看 .py 补丁的生效说明（模板/静态文件写入即生效）
                    --md5 深度校验，--prefix data/ 限定范围
  md5 <路径>        查询云端某文件的 MD5 / 修改时间，并与本地比对
  ui                打印网页版文件查询面板地址

配置：项目根目录 .cloud_sync.json（gitignored），或环境变量
  SR_CLOUD_URL、SR_CLOUD_TOKEN、SR_CLOUD_SHARECODE
"""
import argparse
import hashlib
import io
import json
import os
import ssl
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG_FILE = ROOT / ".cloud_sync.json"

DIRS = ("data/", "ths_data/", ".analysis_history/", "templates/", "static/", "src/", "scripts/")
FILES = frozenset((
    "app.py", "config.py", "requirements.txt", "README.md", "LICENSE",
    "STRATEGY_MARTIN.md", "notify_config.example.json", ".gitignore", ".gitattributes",
))
SECRET = frozenset((".hithink_key.txt", "notify_config.json", ".data_dir.txt"))
SKIP_DIRS = frozenset((".git", "__pycache__", "logs", "png", "design_gallery", "out", "output"))
TAR_LIMIT = 12 * 1024 * 1024
CHUNK_LIMIT = 8 * 1024 * 1024


def load_cfg():
    cfg = {}
    if CFG_FILE.exists():
        try:
            cfg = json.loads(CFG_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            cfg = {}
    url = os.environ.get("SR_CLOUD_URL") or cfg.get("url") or ""
    token = os.environ.get("SR_CLOUD_TOKEN") or cfg.get("token") or ""
    share = os.environ.get("SR_CLOUD_SHARECODE") or cfg.get("sharecode") or ""
    if not token and Path("/tmp/sr_cloud_token.txt").exists():
        token = Path("/tmp/sr_cloud_token.txt").read_text().strip()
    if not url:
        raise SystemExit("缺少云端地址：请在 .cloud_sync.json 配置 url 或设置 SR_CLOUD_URL")
    if not token:
        raise SystemExit("缺少同步令牌：请在 .cloud_sync.json 配置 token 或设置 SR_CLOUD_TOKEN")
    return {"url": url.rstrip("/"), "token": token, "sharecode": share}


def ssl_ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def api(cfg, path, data=None, headers=None, timeout=90, method=None):
    sep = "&" if "?" in path else "?"
    url = cfg["url"] + path + (sep + "sharecode=" + urllib.parse.quote(cfg["sharecode"]) if cfg["sharecode"] else "")
    hdr = {"X-Sync-Token": cfg["token"]}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdr,
                                 method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx()) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"}


def safe_rel(rel):
    if not rel or rel.startswith("/") or "\\" in rel or "\0" in rel or rel.endswith(("-wal", "-shm")):
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p in SECRET or p in SKIP_DIRS for p in parts):
        return False
    return rel in FILES or any(rel.startswith(d) for d in DIRS)


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def local_manifest(prefix="", with_md5=False):
    files = {}
    for d in DIRS:
        top = ROOT / d.rstrip("/")
        if not top.is_dir():
            continue
        for dp, dns, fns in os.walk(top):
            dns[:] = [x for x in dns if x not in SKIP_DIRS]
            for fn in fns:
                full = Path(dp) / fn
                rel = full.relative_to(ROOT).as_posix()
                if not safe_rel(rel) or (prefix and not rel.startswith(prefix)):
                    continue
                try:
                    st = full.stat()
                except OSError:
                    continue
                rec = {"size": st.st_size, "mtime": int(st.st_mtime)}
                if with_md5:
                    try:
                        rec["md5"] = file_md5(full)
                    except OSError:
                        pass
                files[rel] = rec
    for fn in FILES:
        if prefix and not fn.startswith(prefix):
            continue
        full = ROOT / fn
        if not full.is_file():
            continue
        st = full.stat()
        rec = {"size": st.st_size, "mtime": int(st.st_mtime)}
        if with_md5:
            rec["md5"] = file_md5(full)
        files[fn] = rec
    return files


def fmt_size(n):
    return f"{n/1048576:.1f} MB" if n >= 1048576 else f"{n/1024:.1f} KB" if n >= 1024 else f"{n} B"


def compute_diff(local, remote, with_md5=False):
    added, changed, removed = [], [], []
    for rel, lr in local.items():
        rr = remote.get(rel)
        if rr is None:
            added.append(rel)
        elif with_md5 and "md5" in lr and "md5" in rr:
            if lr["md5"] != rr["md5"]:
                changed.append(rel)
        elif lr["size"] != rr["size"] or abs(lr["mtime"] - rr["mtime"]) > 2:
            changed.append(rel)
    for rel in remote:
        if rel not in local:
            removed.append(rel)
    return added, changed, removed


def fetch_remote(cfg, prefix="", with_md5=False):
    q = urllib.parse.urlencode({"prefix": prefix, "md5": "1" if with_md5 else "0"})
    d = api(cfg, "/api/_cloud_sync/manifest?" + q, data=None, timeout=180)
    if not d.get("ok"):
        raise SystemExit("读取云端清单失败：" + str(d.get("error")))
    return d


def cmd_status(cfg, args):
    use_md5 = not args.fast
    r = fetch_remote(cfg, args.prefix, use_md5)
    l = local_manifest(args.prefix, use_md5)
    a, c, d = compute_diff(l, r["files"], use_md5)
    up = sum((ROOT / x).stat().st_size for x in a + c)
    print(f"云端：{r['count']} 个文件 / {fmt_size(r['total_bytes'])} · 数据目录 {r.get('root')}")
    print(f"本地：{len(l)} 个文件 / {fmt_size(sum(v['size'] for v in l.values()))}")
    print(f"差异：新增 {len(a)} · 修改 {len(c)} · 云端多余 {len(d)} · 待上传 {fmt_size(up)}")
    print("校验方式：" + ("MD5 深度比对" if use_md5 else "大小 + 修改时间快速比对"))


def cmd_diff(cfg, args):
    use_md5 = not args.fast
    r = fetch_remote(cfg, args.prefix, use_md5)
    l = local_manifest(args.prefix, use_md5)
    a, c, d = compute_diff(l, r["files"], use_md5)
    for tag, items in (("A", a), ("M", c), ("D", d)):
        for rel in sorted(items):
            size = fmt_size((ROOT / rel).stat().st_size) if tag != "D" else fmt_size(r["files"][rel]["size"])
            print(f"{tag}  {rel}  ({size})")
    print(f"--- A {len(a)} · M {len(c)} · D {len(d)} ---")


def post_tar(cfg, members, deletes=()):
    """把文件打成 ≤12MB 的 tar.gz 分卷发送；单文件 >12MB 走分块接口。"""
    big, small = [], []
    for rel in members:
        full = ROOT / rel
        if full.stat().st_size > TAR_LIMIT:
            big.append(rel)
        else:
            small.append(rel)
    sent = 0
    volumes = []
    batch, batch_size = [], 0
    for rel in small:
        sz = (ROOT / rel).stat().st_size
        if batch and batch_size + sz > TAR_LIMIT:
            volumes.append(batch)
            batch, batch_size = [], 0
        batch.append(rel)
        batch_size += sz
    if batch:
        volumes.append(batch)
    for idx, batch in enumerate(volumes, 1):
        bio = io.BytesIO()
        with tarfile.open(fileobj=bio, mode="w:gz", compresslevel=1) as tf:
            if idx == len(volumes) and deletes:
                info = tarfile.TarInfo(".delete_manifest")
                payload = ("\n".join(deletes) + "\n").encode("utf-8")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            for rel in batch:
                tf.add(str(ROOT / rel), arcname=rel)
        raw = bio.getvalue()
        res = api(cfg, "/api/_cloud_sync", data=raw,
                  headers={"Content-Type": "application/gzip"}, timeout=180)
        if not res.get("ok"):
            raise SystemExit(f"补丁分卷 {idx}/{len(volumes)} 失败：{res.get('error')}")
        sent += len(batch)
        print(f"  分卷 {idx}/{len(volumes)}：{len(batch)} 个文件 / {fmt_size(len(raw))} → OK", flush=True)
    if deletes and not volumes:
        bio = io.BytesIO()
        with tarfile.open(fileobj=bio, mode="w:gz", compresslevel=1) as tf:
            info = tarfile.TarInfo(".delete_manifest")
            payload = ("\n".join(deletes) + "\n").encode("utf-8")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        res = api(cfg, "/api/_cloud_sync", data=bio.getvalue(),
                  headers={"Content-Type": "application/gzip"}, timeout=60)
        print("  仅删除指令 →", res.get("ok"))
    for rel in big:
        full = ROOT / rel
        size = full.stat().st_size
        offset = 0
        with open(full, "rb") as f:
            while offset < size:
                chunk = f.read(CHUNK_LIMIT)
                res = api(cfg, "/api/_cloud_sync/chunk", data=chunk,
                          headers={"X-Sync-Path": rel, "X-Sync-Offset": str(offset),
                                   "Content-Type": "application/octet-stream"}, timeout=180)
                if not res.get("ok"):
                    raise SystemExit(f"大文件分块失败 {rel}@{offset}: {res.get('error')}")
                offset += len(chunk)
        sent += 1
        print(f"  大文件分块：{rel} ({fmt_size(size)}) → OK", flush=True)
    return sent


def cmd_patch(cfg, args):
    use_md5 = not args.fast
    r = fetch_remote(cfg, args.prefix, use_md5)
    l = local_manifest(args.prefix, use_md5)
    a, c, d = compute_diff(l, r["files"], use_md5)
    if args.prefix:
        d = []  # 限定范围时不做全量删除，避免误删范围外文件
    elif not args.delete:
        d = []
    members = sorted(a + c)
    total_local = sum(v["size"] for v in l.values())
    up_bytes = sum((ROOT / x).stat().st_size for x in members)
    print(f"差异：上传 {len(members)} 个（{fmt_size(up_bytes)}）" +
          (f"，删除 {len(d)} 个" if d else "") +
          f" · 全量 {fmt_size(total_local)}，节省 {(1 - up_bytes / max(total_local, 1)) * 100:.1f}%")
    if not members and not d:
        print("云端已是最新，无需补丁。")
        return
    if not args.apply:
        print("预览模式，未执行。加 --apply 应用补丁。")
        return
    t0 = time.time()
    post_tar(cfg, members, d)
    if args.reload and any(x.endswith(".py") for x in members):
        res = api(cfg, "/api/_cloud_sync/reload", data=b"", headers={"Content-Type": "application/json"}, timeout=30)
        print("  源码生效说明：", res.get("message") or res.get("error"))
    print(f"完成，耗时 {time.time()-t0:.1f}s")


def cmd_md5(cfg, args):
    rel = args.path.strip().lstrip("/")
    if not safe_rel(rel):
        raise SystemExit("不安全或不允许的路径：" + rel)
    d = api(cfg, "/api/_cloud_sync/file?" + urllib.parse.urlencode({"path": rel}), data=None, timeout=90)
    if not d.get("ok"):
        raise SystemExit("查询失败：" + str(d.get("error")))
    print(f"云端：{rel}  size={fmt_size(d['size'])}  mtime={d['mtime_str']}  md5={d['md5']}")
    full = ROOT / rel
    if full.is_file():
        lm = file_md5(full)
        st = full.stat()
        print(f"本地：{rel}  size={fmt_size(st.st_size)}  md5={lm}")
        print("结果：" + ("一致" if lm == d["md5"] else "不一致，需要补丁"))
    else:
        print("本地：不存在")


def cmd_ui(cfg, args):
    q = urllib.parse.urlencode({"token": cfg["token"]})
    print(cfg["url"] + "/api/_cloud_sync/ui?" + q +
          ("&sharecode=" + urllib.parse.quote(cfg["sharecode"]) if cfg["sharecode"] else ""))


def main():
    p = argparse.ArgumentParser(description="云端沙箱增量同步")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("status", "diff", "patch"):
        s = sub.add_parser(name)
        s.add_argument("--fast", action="store_true", help="仅按大小+修改时间快速比对（跨发布不建议）")
        s.add_argument("--md5", action="store_true", help="兼容参数：默认已用 MD5 校验")
        s.add_argument("--prefix", default="", help="限定目录前缀，如 data/")
        if name == "patch":
            s.add_argument("--apply", action="store_true", help="实际执行补丁（默认仅预览）")
            s.add_argument("--delete", action="store_true", help="删除云端多余的本地已删文件")
            s.add_argument("--reload", action="store_true", help="补丁含 .py 时触发沙箱自重启")
    s = sub.add_parser("md5")
    s.add_argument("path")
    sub.add_parser("ui")
    args = p.parse_args()
    cfg = load_cfg()
    {"status": cmd_status, "diff": cmd_diff, "patch": cmd_patch,
     "md5": cmd_md5, "ui": cmd_ui}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
