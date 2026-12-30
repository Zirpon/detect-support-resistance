#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后台试跑任务管理器。

设计要点：
  1. 试跑在独立后台线程执行，与 HTTP 请求 / 页面生命周期解耦。
     关闭或刷新页面不会中断任务；重开页面通过轮询任务列表恢复进度与结果。
  2. 不同「试跑范围」可并行执行（最多 MAX_PARALLEL_SCOPES 个），
     各自维护进度、当前标的、耗时与结果。
  3. 同一个「试跑范围」串行执行：
       - 完全相同的任务（范围 + 周期 + 指标 + 公式指纹）在排队/运行中时直接复用，
         不重复提交；
       - 同范围但指标或公式不同的任务进入该范围的等待队列，
         等前一个跑完再自动启动，不并发抢资源。
  4. 轻量任务状态落盘 data/trial_tasks/state.json；服务重启后把未完成任务
     标记为 interrupted，避免前端一直显示「运行中」。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "data" / "trial_tasks"
STATE_FILE = STATE_DIR / "state.json"

MAX_PARALLEL_SCOPES = 4     # 同时运行的不同范围任务上限
MAX_TASKS = 40              # 内存中保留的最近任务数
SUMMARY_KEYS = (
    "id", "status", "scope_key", "scope_label", "indicator", "indicator_name",
    "indicators", "tf", "bars", "total", "done", "stage", "message", "symbol",
    "name", "sector", "kind", "ok", "created_at", "started_at", "finished_at",
    "elapsed", "history_id", "error", "queue_pos",
)

_lock = threading.RLock()
_tasks: "OrderedDict[str, dict]" = OrderedDict()
_scope_owner: dict[str, str] = {}          # scope_key -> running task_id
_scope_queues: dict[str, deque[str]] = {}  # scope_key -> waiting task_ids
_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=MAX_PARALLEL_SCOPES, thread_name_prefix="trial-bg"
)
_loaded = False


class TrialCancelled(Exception):
    pass


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state():
    """只写轻量摘要，不写结果数据；失败不影响任务。"""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        entries = []
        for t in list(_tasks.values())[:MAX_TASKS]:
            s = {k: t.get(k) for k in SUMMARY_KEYS if k != "elapsed"}
            s.pop("result", None)
            entries.append(s)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"entries": entries}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _ensure_loaded():
    """服务启动时恢复状态：中断的旧任务不再显示成运行中。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        for e in _read_state().get("entries", []):
            if e.get("status") in ("queued", "running"):
                e["status"] = "interrupted"
                e["message"] = "服务重启，任务已中断，可重新试跑"
                e["finished_at"] = e.get("finished_at") or _now_str()
            e["result"] = None
            _tasks[e["id"]] = e
    except Exception:
        pass


def _canon(v: Any) -> Any:
    """把范围描述规范化为可哈希 JSON 结构。"""
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple, set)):
        return sorted({_canon(x) for x in v}, key=lambda x: json.dumps(x, ensure_ascii=False, default=str))
    if isinstance(v, dict):
        return {str(k): _canon(val) for k, val in sorted(v.items()) if k != "label"}
    return str(v)


def scope_key(scope: dict | None, tf: str, bars: int) -> str:
    """「同一个试跑范围」的签名：范围定义 + 周期 + 显示根数，与指标/公式无关。"""
    payload = {"scope": _canon(scope or {}), "tf": tf, "bars": int(bars)}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def task_key(skey: str, indicator_id: str, source_hash: str,
             extras: list[dict], extra_hashes: dict[str, str]) -> str:
    """完全相同任务的签名：范围 + 指标组合 + 公式指纹。"""
    parts = [skey, f"{indicator_id}:{source_hash}"]
    for ex in extras:
        parts.append(f"{ex['id']}:{extra_hashes.get(ex['id'], '')}")
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def summary(t: dict) -> dict:
    out = {k: t.get(k) for k in SUMMARY_KEYS}
    st = t.get("status")
    if st == "running" and t.get("started_at"):
        try:
            fmt = "%Y-%m-%d %H:%M:%S"
            out["elapsed"] = round((datetime.now() - datetime.strptime(t["started_at"], fmt)).total_seconds(), 1)
        except ValueError:
            out["elapsed"] = 0
    elif st in ("done", "error", "cancelled", "interrupted") and t.get("started_at") and t.get("finished_at"):
        try:
            fmt = "%Y-%m-%d %H:%M:%S"
            out["elapsed"] = round((datetime.strptime(t["finished_at"], fmt)
                                    - datetime.strptime(t["started_at"], fmt)).total_seconds(), 1)
        except ValueError:
            out["elapsed"] = 0
    else:
        out["elapsed"] = 0
    return out


def list_tasks() -> dict:
    _ensure_loaded()
    with _lock:
        items = [summary(t) for t in _tasks.values()]
    active = sum(1 for x in items if x["status"] in ("running", "queued"))
    return {"tasks": items, "max_parallel": MAX_PARALLEL_SCOPES, "active": active}


def get_task(tid: str, *, with_result: bool = False) -> dict | None:
    _ensure_loaded()
    with _lock:
        t = _tasks.get(tid)
        if not t:
            return None
        out = summary(t)
        if with_result:
            out["result"] = t.get("result")
        return out


def _start(task: dict, ctx: dict, archive_fn: Callable):
    with _lock:
        if task["status"] in ("cancelled", "done", "error"):
            return
        task["status"] = "running"
        task["started_at"] = _now_str()
        task["stage"] = "run"
        task["queue_pos"] = 0
        _scope_owner[task["scope_key"]] = task["id"]
        _save_state()
    _executor.submit(_run, task, ctx, archive_fn)


def submit(ctx: dict, *, archive_fn: Callable) -> dict:
    """提交后台试跑任务；同范围不并发，完全相同任务直接复用。

    ctx 需含：data_dir, indicator, symbols, tf, bars, source, scope, extras,
              hashes(dict: source_hash), scope_label
    """
    _ensure_loaded()
    from src import trial_history

    skey = scope_key(ctx["scope"], ctx["tf"], ctx["bars"])
    ind = ctx["indicator"]
    source_h = ctx["hashes"].get(ind["id"], trial_history.source_hash(ctx.get("source") or ind["source"]))
    extra_hashes = {ex["id"]: ctx["hashes"].get(ex["id"], trial_history.source_hash(ex["source"]))
                    for ex in ctx["extras"]}
    tkey = task_key(skey, ind["id"], source_h, ctx["extras"], extra_hashes)

    with _lock:
        # 正在运行或排队的完全相同任务：直接复用，避免重复计算
        for old in _tasks.values():
            if old.get("task_key") == tkey and old.get("status") in ("queued", "running"):
                return {"task": summary(old), "reused": True, "reason": "same_task"}

        tid = uuid.uuid4().hex[:12]
        now = _now_str()
        task = {
            "id": tid,
            "status": "queued",
            "scope_key": skey,
            "task_key": tkey,
            "scope_label": ctx.get("scope_label") or "自定义范围",
            "indicator": ind["id"],
            "indicator_name": ind["name"],
            "indicators": [{"id": x["id"], "name": x["name"]} for x in [ind] + ctx["extras"]],
            "tf": ctx["tf"],
            "bars": int(ctx["bars"]),
            "total": len(ctx["symbols"]),
            "done": 0,
            "stage": "queued",
            "message": "等待中…",
            "symbol": "", "name": "", "sector": "", "kind": "", "ok": None,
            "created_at": now, "started_at": None, "finished_at": None,
            "history_id": None, "error": None, "queue_pos": 0,
            "cancel_requested": False,
            "result": None,
            "_ctx": ctx,
        }
        _tasks[tid] = task
        _tasks.move_to_end(tid, last=False)   # 最新任务排在最前
        while len(_tasks) > MAX_TASKS:
            oldest = next(reversed(_tasks))
            _tasks.pop(oldest, None)

        owner = _scope_owner.get(skey)
        if owner and owner in _tasks and _tasks[owner]["status"] in ("running", "queued"):
            # 同范围已有任务：排队，不并发
            q = _scope_queues.setdefault(skey, deque())
            q.append(tid)
            task["queue_pos"] = len(q)
            task["message"] = f"同范围排队中（第 {len(q)} 位）"
            _save_state()
            return {"task": summary(task), "reused": False, "reason": "queued"}

        _start(task, ctx, archive_fn)
        return {"task": summary(task), "reused": False, "reason": "started"}


def _release_scope(task: dict, ctx: dict, archive_fn: Callable):
    """当前任务结束后，唤醒同范围队列中的下一个任务。"""
    skey = task["scope_key"]
    with _lock:
        if _scope_owner.get(skey) == task["id"]:
            _scope_owner.pop(skey, None)
        q = _scope_queues.get(skey)
        while q:
            nxt = q.popleft()
            t = _tasks.get(nxt)
            if t and t["status"] == "queued" and not t.get("cancel_requested"):
                _start(t, t.get("_ctx") or ctx, archive_fn)
                return
        _scope_queues.pop(skey, None)


def _run(task: dict, ctx: dict, archive_fn: Callable):
    from src import workbench as wb
    sink = {"events": []}
    gen = None
    try:
        gen = wb.iter_trial(
            ctx["data_dir"], ctx["indicator"], ctx["symbols"],
            tf=ctx["tf"], bars=ctx["bars"], source=ctx.get("source"),
            scope=ctx["scope"], extra_indicators=ctx["extras"], sink=sink,
        )
        for ev in gen:
            if task.get("cancel_requested"):
                raise TrialCancelled()
            kind = ev.get("event")
            with _lock:
                if kind == "start":
                    task["total"] = ev.get("total", task["total"])
                    task["stage"] = "sync"
                    task["message"] = "准备中…"
                elif kind == "progress":
                    task["stage"] = ev.get("stage", "run")
                    task["done"] = ev.get("done", task["done"])
                    task["total"] = ev.get("total", task["total"])
                    task["symbol"] = ev.get("symbol", "")
                    task["name"] = ev.get("name", "")
                    task["sector"] = ev.get("sector", "")
                    task["kind"] = ev.get("kind", "")
                    task["ok"] = ev.get("ok")
                    task["message"] = ev.get("message") or (
                        f"{ev.get('symbol', '')} {ev.get('name', '')}"
                    )
                elif kind == "done":
                    result = ev.get("result") or {}
                    try:
                        tid = archive_fn(result, sink)
                    except Exception:
                        tid = None
                    if tid:
                        result["history_id"] = tid
                    task["result"] = result
                    task["history_id"] = tid
                    task["done"] = task["total"]
                    task["status"] = "done"
                    task["stage"] = "done"
                    task["finished_at"] = _now_str()
                    task["message"] = (
                        f"完成 {result.get('tested', 0)} 只"
                        + (f" · 已存档 {tid}" if tid else "")
                    )
                    _save_state()
        # iter_trial 正常结束却没有 done 事件
        with _lock:
            if task["status"] == "running":
                task["status"] = "error"
                task["stage"] = "error"
                task["error"] = "试跑未返回结果"
                task["message"] = "试跑未返回结果"
                task["finished_at"] = _now_str()
                _save_state()
    except TrialCancelled:
        with _lock:
            task["status"] = "cancelled"
            task["stage"] = "cancelled"
            task["message"] = "已取消"
            task["finished_at"] = _now_str()
            _save_state()
    except Exception as e:
        with _lock:
            task["status"] = "error"
            task["stage"] = "error"
            task["error"] = str(e)[:300]
            task["message"] = "失败：" + str(e)[:120]
            task["finished_at"] = _now_str()
            _save_state()
    finally:
        if gen is not None:
            try:
                gen.close()
            except Exception:
                pass
        with _lock:
            task.pop("_ctx", None)
        try:
            _release_scope(task, ctx, archive_fn)
        except Exception:
            pass


def cancel(tid: str) -> dict:
    _ensure_loaded()
    with _lock:
        task = _tasks.get(tid)
        if not task:
            return {"ok": False, "error": "任务不存在"}
        st = task["status"]
        if st in ("done", "error", "cancelled", "interrupted"):
            return {"ok": True, "status": st}
        task["cancel_requested"] = True
        if st == "queued":
            q = _scope_queues.get(task["scope_key"])
            if q and tid in q:
                q.remove(tid)
            task["status"] = "cancelled"
            task["stage"] = "cancelled"
            task["message"] = "已取消"
            task["finished_at"] = _now_str()
            _save_state()
            return {"ok": True, "status": "cancelled"}
        return {"ok": True, "status": "running"}
    # 运行中的任务由 _run 循环检测到 cancel_requested 后收尾


def delete(tid: str) -> bool:
    _ensure_loaded()
    with _lock:
        task = _tasks.get(tid)
        if not task:
            return False
        if task["status"] in ("running", "queued"):
            return False
        _tasks.pop(tid, None)
        _save_state()
        return True


def clear_finished() -> int:
    _ensure_loaded()
    with _lock:
        ids = [k for k, t in _tasks.items() if t["status"] not in ("running", "queued")]
        for k in ids:
            _tasks.pop(k, None)
        _save_state()
        return len(ids)
