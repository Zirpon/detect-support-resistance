"""
支撑/阻力位检测 Web 应用（本地数据版）

数据源：用户指定的本地文件夹，内含 parquet K线文件
- GET /                          首页
- GET /api/data_dir              获取/设置数据文件夹路径
- POST /api/data_dir             设置数据文件夹路径
- GET /api/instruments           列出当前数据文件夹内全部品种及可用周期
- GET /api/analyze               单品种分析（自动记录历史）
- GET /api/analyze_all           一键分析全部品种（返回汇总，自动记录历史）
- GET /api/history               历史记录列表（轻量元数据）
- GET /api/history/latest        最近一次完整分析结果
- GET /api/history/<id>          指定记录的完整结果
- POST /api/history/clear        清空历史
- GET /api/strategy/martin       Martin 窄止损高R策略（回调/突破/财报跳空）
"""

import os
import re
import sys
import json
import time
import uuid
import subprocess
import threading
from datetime import datetime
from typing import Optional

from flask import Flask, render_template, jsonify, request, session, Response, stream_with_context

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from src.local_data_loader import (
    list_instruments, load_kline, iter_all_instruments,
    TIMEFRAME_LABELS, pick_mtf_timeframes,
)
from src.live_kline import load_live_kline
from src.sr_engine import (
    DIRECTION_LABELS, SREngine, attach_mtf, build_summary, get_calibration,
    get_prob_models,
)
from src.strategies import get_strategy
from src.scan_metrics import scan_metrics, trend_rank as _trend_rank, long_score as _long_score
from src import scan_snapshot, asset_classify, live_monitor
from src.money_flow import fetch_market_moneyflow

app = Flask(__name__)
app.secret_key = "density-sr-local-futures"
app.json.compact = True   # 避免 debug 模式把大 JSON 缩进美化，减小体积与序列化耗时


@app.after_request
def _gzip_large_json(resp):
    """大 JSON（如全盘试跑历史 5586 行结果）启用 gzip，传输量可降 10 倍以上。"""
    if resp.status_code != 200 or resp.is_streamed or resp.direct_passthrough:
        return resp
    if resp.mimetype != "application/json" or "gzip" in (resp.headers.get("Content-Encoding") or ""):
        return resp
    if "gzip" not in request.headers.get("Accept-Encoding", ""):
        return resp
    data = resp.get_data()
    if len(data) < 8192:
        return resp
    import gzip as _gzip
    resp.set_data(_gzip.compress(data, compresslevel=5))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Vary"] = "Accept-Encoding"
    return resp

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_BOOT_TIME = time.time()  # 当前 worker 进程启动时间（debug 模式每次重载会刷新）
_DAILY_STATUS_FILE = os.path.join(_PROJECT_ROOT, "data", "daily_job_status.json")

# 全局共享状态：当前选定的数据文件夹（持久化到本地文件，重启后自动恢复）
_state_lock = threading.Lock()
_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".data_dir.txt")


def _load_saved_dir() -> str:
    # 云环境优先由 SR_DATA_DIR 指定数据目录（避免照搬本机 .data_dir.txt 绝对路径）
    env_dir = os.environ.get("SR_DATA_DIR", "").strip()
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    try:
        with open(_STATE_FILE, "r", encoding="utf-8") as f:
            path = f.read().strip()
        if path and os.path.isdir(path):
            return path
    except OSError:
        pass
    # 云端打包上传时默认回退到项目根目录下的 ths_data
    default_dir = os.path.join(_PROJECT_ROOT, "ths_data")
    return default_dir if os.path.isdir(default_dir) else ""


_state = {"data_dir": _load_saved_dir()}


def get_data_dir() -> str:
    return _state["data_dir"]


def set_data_dir(path: str):
    _state["data_dir"] = path
    try:
        with open(_STATE_FILE, "w", encoding="utf-8") as f:
            f.write(path)
    except OSError:
        pass  # 持久化失败不影响本次会话


_ENGINE = SREngine()


# ---------------------------------------------------------------------------
# 股票中文名称：本地映射表（代码 → 名称），不依赖运行时 API Key
# ---------------------------------------------------------------------------
_NAMES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "stock_names.json")


_names_cache = {"mtime": None, "data": {}}


def _load_stock_names() -> dict:
    """带 mtime 缓存的名称表：外部脚本更新文件后自动重载，无需重启服务。"""
    try:
        mtime = os.path.getmtime(_NAMES_FILE)
    except OSError:
        return _names_cache["data"]
    if _names_cache["mtime"] != mtime:
        try:
            with open(_NAMES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            _names_cache["data"] = data if isinstance(data, dict) else {}
            _names_cache["mtime"] = mtime
        except (OSError, ValueError):
            pass
    return _names_cache["data"]


def stock_name(symbol: str) -> str:
    """代码 → 中文名；找不到时返回原代码。"""
    return _load_stock_names().get(str(symbol).strip(), str(symbol).strip())


@app.route("/api/names")
def api_names():
    """按代码查询中文名。支持 ?code=600519 或 ?codes=600519,000001。"""
    names = _load_stock_names()
    code = (request.args.get("code") or "").strip()
    codes = (request.args.get("codes") or "").strip()
    if code:
        return jsonify({"code": code, "name": names.get(code, code)})
    if codes:
        parts = [c.strip() for c in codes.split(",") if c.strip()]
        return jsonify({"names": {c: names.get(c, c) for c in parts}})
    # 无参数：返回全量映射（前端一次缓存）
    return jsonify({"names": names})


# ---------------------------------------------------------------------------
# 分析历史：每次分析落盘，刷新页面/重启服务都能恢复上一次结果
# 索引文件只存轻量元数据；完整结果各自存成 <id>.json，避免单文件膨胀。
# ---------------------------------------------------------------------------
_HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".analysis_history")
_HISTORY_INDEX = os.path.join(_HISTORY_DIR, "index.json")
_HISTORY_MAX = 40  # 最多保留的记录数，超出淘汰最旧的
_history_lock = threading.Lock()


def _hist_id_valid(hid: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{14}-[0-9a-f]{6}", hid or ""))


def _read_history_index() -> list:
    try:
        with open(_HISTORY_INDEX, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("entries", []) if isinstance(data, dict) else []
    except (OSError, ValueError, TypeError):
        return []


def _write_history_index(entries: list):
    os.makedirs(_HISTORY_DIR, exist_ok=True)
    tmp = _HISTORY_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"entries": entries}, f, ensure_ascii=False)
    os.replace(tmp, _HISTORY_INDEX)


def _make_meta(kind: str, params: dict, result: dict) -> dict:
    """从分析结果里提取轻量摘要，供历史列表展示（不含完整 K 线）。"""
    meta = {
        "kind": kind,
        "symbol": params.get("symbol", ""),
        "name": stock_name(params.get("symbol", "")) if kind == "single" else "",
        "tf": params.get("tf", "D1"),
        "tf_label": result.get("tf_label", params.get("tf", "D1")),
        "direction": params.get("direction", "long"),
        "n_zones": params.get("n_zones"),
        "window": params.get("window"),
    }
    if kind == "single":
        meta.update({
            "name": stock_name(params.get("symbol", "")),
            "title": result.get("stock_name") or params.get("symbol", ""),
            "price": result.get("current_price"),
            "change_pct": result.get("change_pct"),
            "headline": (result.get("summary") or {}).get("headline", ""),
            "data_bars": result.get("data_bars"),
        })
    else:
        s = result.get("summary") or {}
        meta.update({
            "title": s.get("tf_label", "全部品种") + " 全市场扫描",
            "analyzed": s.get("analyzed"),
            "total": s.get("total"),
            "direction_label": s.get("direction_label", ""),
        })
    return meta


def _prune_legacy_all_history():
    """一次性清理旧版全盘扫描写入 .analysis_history 的 6MB JSON（已由 SQLite 永久留存）。"""
    entries = _read_history_index()
    legacy = [e for e in entries if e.get("kind") == "all"]
    if not legacy:
        return
    with _history_lock:
        for e in legacy:
            try:
                os.remove(os.path.join(_HISTORY_DIR, e["id"] + ".json"))
            except OSError:
                pass
        _write_history_index([e for e in entries if e.get("kind") != "all"])


def save_analysis(kind: str, params: dict, result: dict):
    """保存一次分析结果；失败不影响主流程。返回记录 id 或 None。

    单品种分析写入 .analysis_history；全盘扫描由 scan_snapshot（SQLite snap_meta）
    永久留存全部历史快照，不再写入 6MB 级 JSON 以免淹没单品种历史。
    """
    if kind == "all":
        return None
    try:
        now = datetime.now()
        hid = now.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
        entry = {
            "id": hid,
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": kind,
            "params": params,
            "meta": _make_meta(kind, params, result),
        }
        with _history_lock:
            os.makedirs(_HISTORY_DIR, exist_ok=True)
            # 完整结果单独落盘
            with open(os.path.join(_HISTORY_DIR, hid + ".json"), "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False)
            entries = _read_history_index()
            entries.insert(0, entry)
            # 淘汰超限记录
            while len(entries) > _HISTORY_MAX:
                old = entries.pop()
                try:
                    os.remove(os.path.join(_HISTORY_DIR, old["id"] + ".json"))
                except OSError:
                    pass
            _write_history_index(entries)
        return hid
    except Exception:
        return None


def _read_history_result(hid: str):
    try:
        with open(os.path.join(_HISTORY_DIR, hid + ".json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _kline_to_json(df, n_bars: int = 150) -> dict:
    def _fmt(d):
        s = d.strftime("%Y-%m-%d %H:%M") if hasattr(d, "hour") else d.strftime("%Y-%m-%d")
        return s[:-6] if s.endswith(" 00:00") else s   # 日线去掉多余的 00:00
    recent = df.tail(n_bars)
    return {
        "dates": [_fmt(d) for d in recent["date"].tolist()],
        "open": [round(float(x), 4) for x in recent["open"].tolist()],
        "high": [round(float(x), 4) for x in recent["high"].tolist()],
        "low": [round(float(x), 4) for x in recent["low"].tolist()],
        "close": [round(float(x), 4) for x in recent["close"].tolist()],
        "volume": [int(x) for x in recent["volume"].tolist()],
        "amount": [round(float(x), 2) for x in recent["amount"].tolist()] if "amount" in recent.columns else None,
        "turn": [round(float(x), 2) for x in recent["turn"].tolist()] if "turn" in recent.columns else None,
    }


def _analyze_df(df, window: int, n_zones: int, symbol: str, tf: str,
                do_mtf: bool = True, mtf_frames=None,
                direction: str = "long") -> dict:
    """
    对单个 DataFrame 执行完整分析。

    算法走 src/sr_engine.SREngine（即回测里验证过的 V3Fusion），
    不再复制一套线上逻辑。window 参数保留用于兼容前端，
    实际回看长度由 V3Params.lookback / hist_lookback 控制。
    """
    if len(df) < 60:
        raise ValueError(f"数据不足：仅 {len(df)} 条，需要 ≥ 60 条")

    current_price = float(df["close"].iloc[-1])
    latest_pct = float(df["pct_chg"].iloc[-1]) if "pct_chg" in df.columns else 0.0

    eng = SREngine(n_zones=n_zones * 2)
    zones, info = eng.detect(df, symbol)
    if info.get("error"):
        raise ValueError(info["error"])

    # 多周期关键位：先各自检测，再按 ATR 距离标注共振
    mtf_zones = []
    if do_mtf and mtf_frames:
        for fr in mtf_frames:
            code = fr["tf"]
            if code == tf:
                continue
            ndf = fr.get("df")
            if ndf is None or len(ndf) < 60:
                continue
            try:
                nz, _ = SREngine(n_zones=n_zones * 2).detect(ndf, symbol)
                mtf_zones.append({
                    "tf": code,
                    "tf_label": TIMEFRAME_LABELS.get(code, code),
                    "zones": nz,
                })
            except Exception:
                pass
        attach_mtf(zones, mtf_zones, info["atr"])

    summary = build_summary(zones, df, direction, info)

    return {
        "stock_name": stock_name(symbol),
        "stock_code": symbol,
        "current_price": round(current_price, 4),
        "change_pct": round(latest_pct, 2),
        "window": window,
        "n_zones": len(zones),
        "data_bars": len(df),
        "zones": zones,
        "summary": summary,
        "engine": info,
        "mtf_zones": mtf_zones,
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/data_dir", methods=["GET", "POST"])
def api_data_dir():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        path = (data.get("path") or "").strip()
        if not path:
            return jsonify({"error": "未提供路径"}), 400
        if not os.path.isdir(path):
            return jsonify({"error": f"文件夹不存在: {path}"}), 400
        set_data_dir(path)
        return jsonify({"ok": True, "path": path})
    # GET
    path = get_data_dir()
    return jsonify({"path": path, "set": bool(path)})


@app.route("/api/pick_dir")
def api_pick_dir():
    """弹出系统原生文件夹选择对话框，返回所选绝对路径（本地应用专用）"""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title="选择数据文件夹")
        root.destroy()
        return jsonify({"path": path or ""})
    except Exception as e:
        return jsonify({"error": f"无法打开文件夹选择器: {e}", "path": ""}), 500


@app.route("/api/instruments")
def api_instruments():
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    if not os.path.isdir(data_dir):
        return jsonify({"error": f"文件夹不存在: {data_dir}"}), 400
    instruments = list_instruments(data_dir)
    return jsonify({
        "data_dir": data_dir,
        "count": len(instruments),
        "instruments": [{"symbol": s, "name": stock_name(s), "timeframes": tfs}
                        for s, tfs in instruments.items()],
        "tf_labels": TIMEFRAME_LABELS,
    })


@app.route("/api/moneyflow", methods=["GET", "POST"])
def api_moneyflow():
    """实时资金流：主力净流入/净占比/超大单/大单/中单/小单 + VWAP 近似主力成本。

    东方财富免费接口，盘中实时、收市定格（与同花顺资金分析窗口行为一致）。
    """
    from src.money_flow import fetch_moneyflow
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        codes = payload.get("codes") or []
        force = bool(payload.get("force"))
    else:
        codes = (request.args.get("codes") or "").split(",")
        force = request.args.get("force") == "1"
    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes:
        return jsonify({"error": "缺少 codes 参数"}), 400
    if len(codes) > 8000:
        codes = codes[:8000]
    try:
        flows = fetch_moneyflow(codes, force=force)
    except Exception as e:
        return jsonify({"error": f"资金流获取失败: {e}", "flows": {}}), 502
    return jsonify({"ok": True, "trading": _mf_trading_now(), "flows": flows})


def _mf_trading_now():
    try:
        from src.money_flow import _is_trading_now
        return _is_trading_now()
    except Exception:
        return False


@app.route("/api/moneyflow/chart")
def api_moneyflow_chart():
    """资金流曲线：分时（主力流入/流出/净流入累计 + 分时成本VWAP）+ 近20日。"""
    from src.money_flow import fetch_flow_chart
    code = (request.args.get("code") or "").strip()
    days = int(request.args.get("days") or 20)
    force = request.args.get("force") == "1"
    if not (len(code) == 6 and code.isdigit()):
        return jsonify({"error": "缺少有效 code 参数"}), 400
    try:
        return jsonify({"ok": True, **fetch_flow_chart(code, days=days, force=force)})
    except Exception as e:
        return jsonify({"error": f"资金流曲线获取失败: {e}"}), 502


@app.route("/api/analyze")
def api_analyze():
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400

    symbol = (request.args.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"error": "请选择品种"}), 400

    tf = (request.args.get("tf") or "D1").strip().upper()
    try:
        window = int(request.args.get("window", config.DEFAULT_WINDOW))
    except ValueError:
        window = config.DEFAULT_WINDOW
    try:
        n_zones = int(request.args.get("n_zones", config.DEFAULT_N_ZONES))
    except ValueError:
        n_zones = config.DEFAULT_N_ZONES
    use_mtf = request.args.get("mtf", "true").lower() in ("true", "1", "yes")
    direction = (request.args.get("direction") or "long").strip().lower()
    if direction not in DIRECTION_LABELS:
        direction = "long"

    window = max(10, min(window, 500))
    n_zones = max(1, min(n_zones, 8))

    try:
        df, live_ok = load_live_kline(data_dir, symbol, tf)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"读取数据失败: {e}"}), 500

    # 多时间框架：自适应选择邻居周期并加载
    mtf_frames = None
    if use_mtf:
        instruments = list_instruments(data_dir)
        available_tfs = instruments.get(symbol, [])
        neighbors = pick_mtf_timeframes(tf, available_tfs)
        mtf_frames = []
        for ntf, nweight, nwin in neighbors:
            if ntf == tf:
                mtf_frames.append({"tf": ntf, "df": df, "weight": nweight, "window": nwin})
            else:
                try:
                    ndf, _ = load_live_kline(data_dir, symbol, ntf)
                    if len(ndf) >= 3:
                        mtf_frames.append({"tf": ntf, "df": ndf, "weight": nweight, "window": nwin})
                except Exception:
                    pass  # 该周期数据不存在或读取失败，跳过

    try:
        result = _analyze_df(df, window=window, n_zones=n_zones,
                             symbol=symbol, tf=tf,
                             do_mtf=use_mtf, mtf_frames=mtf_frames,
                             direction=direction)
        result["tf"] = tf
        result["tf_label"] = TIMEFRAME_LABELS.get(tf, tf)
        result["live"] = live_ok
        result["kline"] = _kline_to_json(df, n_bars=730 if tf in ("D1", "W1") else 1023)
        if request.args.get("no_history") not in ("1", "true"):
            save_analysis("single", {
                "symbol": symbol, "tf": tf, "window": window, "n_zones": n_zones,
                "direction": direction, "mtf": use_mtf,
            }, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"分析失败: {e}"}), 500


@app.route("/api/strategy/martin")
def api_strategy_martin():
    """
    Martin 窄止损高 R 策略分析。

    参数：symbol, tf, account(可选,默认10000), risk(可选,默认0.005),
          market_trend(可选: up/down/flat)
    返回：三种买法信号、止损、仓位、R目标、卖出计划、环境过滤、选股扫描。
    """
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400

    symbol = (request.args.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"error": "请选择品种"}), 400
    tf = (request.args.get("tf") or "D1").strip().upper()

    try:
        account = float(request.args.get("account", 10000))
    except (TypeError, ValueError):
        account = 10000.0
    try:
        risk = float(request.args.get("risk", 0.005))
    except (TypeError, ValueError):
        risk = 0.005
    risk = max(0.0005, min(risk, 0.05))
    market_trend = (request.args.get("market_trend") or "").strip().lower() or None

    try:
        df, live_ok = load_live_kline(data_dir, symbol, tf)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"读取数据失败: {e}"}), 500

    try:
        strat = get_strategy("martin")
        result = strat.analyze(df, symbol, tf, account=account, risk=risk,
                               market_trend=market_trend).to_dict()
        result["stock_name"] = stock_name(symbol)
        result["stock_code"] = symbol
        result["tf"] = tf
        result["tf_label"] = TIMEFRAME_LABELS.get(tf, tf)
        result["strategy_key"] = "martin"
        result["strategy_title"] = strat.title
        # 附上 K 线与策略指标线，供前端叠加到图表
        k = _kline_to_json(df, n_bars=730 if tf in ("D1", "W1") else 1023)
        ind = result["indicators"]
        n = len(k.get("close", []))
        def _tail_line(period):
            s = df["close"].astype(float).ewm(span=period, adjust=False).mean()
            return [round(float(v), 6) if v == v else None for v in s.tail(n)]
        overlay = {
            "ema9": _tail_line(9), "ema21": _tail_line(21),
            "ema50": _tail_line(50), "ema150": _tail_line(150),
        }
        # AVWAP 从锚点起算，对齐到最后 n 根
        from src.strategies import indicators as _indi
        av = _indi.avwap(df, int(ind.get("avwap_anchor") or 0))
        overlay["avwap"] = [round(float(v), 6) if v == v else None for v in av.tail(n)]
        result["kline"] = k
        result["overlay"] = overlay
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"策略分析失败: {e}"}), 500


# 全品种排序字段：前端下拉框与后端共用同一份定义，避免"界面显示的排序"和
# "落盘历史的排序"不一致。long_score 为默认（A股只能做多，优先上涨趋势）。
SORT_FIELDS = {
    "long":          ("做多适宜度（默认）", "trend_rank, p_effective, p_hold, 距支撑, 当日涨跌"),
    "p_effective":   ("有效概率", "P(touch) × P(hold)"),
    "p_touch":       ("触及概率", "未来 40 日走到关键位的概率"),
    "p_hold":        ("守住概率", "走到后不跌穿的概率"),
    "change_pct":    ("当日涨跌幅", "最新一根 K 线涨跌幅"),
    "main_net":      ("主力净流入", "当日主力净流入（东财口径，超大单+大单）"),
    "main_pct":      ("主力净占比", "主力净流入 / 成交额"),
    "trend":         ("趋势强弱", "上涨 > 震荡 > 下跌"),
    "nearest_dist":  ("距关键位", "距最近关键位的绝对距离"),
    "n_events":      ("历史被测试次数", "关键位历史有效测试次数"),
    "symbol":        ("品种代码", "代码字典序"),
    "industry":      ("所属板块", "申万一级 / 二级板块字典序"),
}


def sort_rows(rows: list, sort_by: str = "long", desc: bool = True) -> list:
    """稳定排序；空值恒排末尾，避免出现一堆 0% 抢在前面。"""
    key = sort_by if sort_by in SORT_FIELDS else "long"
    if key == "long":
        getter = lambda r: r.get("long_score")
    elif key == "trend":
        getter = lambda r: r.get("trend_rank")
    elif key == "nearest_dist":
        getter = lambda r: (abs(r["nearest_distance_pct"])
                            if r.get("nearest_distance_pct") is not None else None)
    elif key == "symbol":
        getter = lambda r: str(r.get("symbol") or "")
    else:
        getter = lambda r: r.get(key)

    # 字符串降序用包装类处理，避免对 str 取负
    class _DescStr:
        __slots__ = ("v",)
        def __init__(self, v): self.v = v
        def __lt__(self, other): return self.v > other.v
        def __eq__(self, other): return self.v == other.v

    def wrapped(r):
        v = getter(r)
        sym = str(r.get("symbol") or "")
        if v is None:
            return (1, 0, sym)          # 空值恒置底
        if isinstance(v, str):
            return (0, _DescStr(v) if desc else v, sym)
        return (0, -v if desc else v, sym)

    return sorted(rows, key=wrapped)


def _sector_of(symbol: str) -> str:
    """板块标签，用于后台扫描进度展示。"""
    s = str(symbol or "")
    if s.startswith(("51", "52", "56", "58", "159")):
        return "ETF"
    if s.startswith(("16", "17", "50")):
        return "LOF"
    if s.startswith("920") or s.startswith(("43", "83", "87")):
        return "北交所"
    if s.startswith("688"):
        return "科创板"
    if s.startswith(("300", "301")):
        return "创业板"
    if s.startswith("6"):
        return "沪市主板"
    if s.startswith(("0", "3")):
        return "深市主板"
    return "其他"


def _scan_one(args):
    """多进程扫描工作单元（只读 parquet，不触碰 SQLite）。"""
    data_dir, symbol, tf, n_zones, direction, nm = args
    try:
        df = load_kline(data_dir, symbol, tf)
        if len(df) < 15:
            return symbol, None, f"数据不足({len(df)}条)"
        return symbol, scan_metrics(df, symbol, n_zones=n_zones,
                                    direction=direction, tf=tf, name=nm), None
    except Exception as e:
        return symbol, None, str(e)


def compute_analyze_all(data_dir: str, tf: str, window: int, n_zones: int,
                        direction: str, sort_by: str = "long",
                        desc: bool = True, save: bool = True,
                        write_snapshot: bool = True, enrich_moneyflow: bool = True,
                        progress_cb=None, source: str = "manual",
                        workers: int = 4) -> dict:
    """全品种扫描核心逻辑：Web API 与每日定时任务共用，保证结果口径一致。

    一次扫描同时完成：
      1. 全部品种的支撑/阻力/双概率/趋势/距离指标（含带外参考位兜底）
      2. 全市场资金流（主力净流入/净占比/四档单/成本近似）
      3. 写入 SQLite 快照 + 预排序序列表（网页直接分页读取，毫秒级）
    """
    instruments = list_instruments(data_dir)
    rows = []
    errors = []
    targets = [(s, tfs) for s, tfs in instruments.items() if tf in tfs]
    total = len(targets)

    tasks = [(data_dir, s, tf, n_zones, direction, stock_name(s)) for s, _ in targets]

    if progress_cb:
        # 首批并行结果产生前（约 10 秒）先报一次总数，避免进度停留在初始化
        progress_cb("scan", 0, total, "", "", "", f"并行扫描 {total} 只标的…")

    def _collect(iterator):
        for idx, (symbol, row, err) in enumerate(iterator, 1):
            if progress_cb:
                progress_cb("scan", idx, total, symbol, row.get("name") if row else stock_name(symbol),
                            _sector_of(symbol), "")
            if row is not None:
                rows.append(row)
            elif err is not None:
                errors.append({"symbol": symbol, "reason": err})

    if workers > 1 and os.name == "posix" and len(tasks) > 200:
        try:
            import multiprocessing as mp
            # fork 子进程只读 parquet，不触碰 SQLite/Flask 锁；约 1.6x 加速
            with mp.get_context("fork").Pool(processes=workers) as pool:
                _collect(pool.imap_unordered(_scan_one, tasks, chunksize=8))
        except Exception:
            rows, errors = [], []
            _collect((_scan_one(t) for t in tasks))
    else:
        _collect((_scan_one(t) for t in tasks))

    flows = {}
    if enrich_moneyflow:
        def _mf_prog(page, pages, mtotal, got, msg):
            if progress_cb:
                progress_cb("moneyflow", page, pages, "", "",
                            "全市场资金流", msg or f"已获取 {got} 只")
        try:
            flows = fetch_market_moneyflow(
                progress=_mf_prog,
                fallback_codes=[str(r.get("symbol") or "") for r in rows],
                sina_fallback=True)
        except Exception as e:
            if progress_cb:
                progress_cb("moneyflow", 0, 0, "", "", "全市场资金流", f"获取失败：{e}")
        if flows:
            for r in rows:
                fl = flows.get(str(r.get("symbol") or ""))
                if fl:
                    for c in ("main_net", "main_pct", "xl", "l", "m", "s",
                              "amount", "vwap", "flow_src", "flow_ts"):
                        if c in fl:
                            r[c] = fl[c]

    rows = sort_rows(rows, sort_by, desc)

    calib = get_calibration()
    probs = get_prob_models()
    n_adj = sum(1 for r in rows if r.get("adjusted"))
    n_up = sum(1 for r in rows if r.get("trend_label") == "上涨")
    n_down = sum(1 for r in rows if r.get("trend_label") == "下跌")
    summary = {
        "total": len(rows) + len(errors),
        "analyzed": len(rows),
        "failed": len(errors),
        "n_adjusted": n_adj,
        "n_unadjusted": len(rows) - n_adj,
        "n_up": n_up,
        "n_down": n_down,
        "tf": tf,
        "tf_label": TIMEFRAME_LABELS.get(tf, tf),
        "window": window,
        "n_zones": n_zones,
        "direction": direction,
        "direction_label": DIRECTION_LABELS.get(direction, direction),
        "data_dir": data_dir,
        "calibrated": calib.ok,
        "prob_ready": probs.ok,
        "moneyflow_count": len(flows),
        "sort_by": sort_by if sort_by in SORT_FIELDS else "long",
        "sort_desc": bool(desc),
        "sort_label": SORT_FIELDS.get(sort_by, SORT_FIELDS["long"])[0],
        "sort_basis": SORT_FIELDS.get(sort_by, SORT_FIELDS["long"])[1],
    }

    payload = {"summary": summary, "rows": rows, "errors": errors}
    if write_snapshot:
        if progress_cb:
            progress_cb("snapshot", 1, 1, "", "", "写入快照",
                        "正在写入 SQLite 快照与预排序索引（约 10~30 秒）…")
        snap_id = scan_snapshot.write_snapshot(payload, source=source, moneyflow=flows or None)
        summary["snap_id"] = snap_id
    if save:
        save_analysis("all", {
            "tf": tf, "window": window, "n_zones": n_zones, "direction": direction,
        }, payload)
    return payload


# ===== 后台全品种扫描状态（页面关闭不中断） =====
_SCAN_STATE = {"running": False, "kind": "", "stage": "", "pct": 0,
               "done": 0, "total": 0, "symbol": "", "name": "",
               "sector": "", "msg": "", "ts": "", "error": ""}
_SCAN_LOCK = threading.Lock()


def _update_scan_state(**kw):
    with _SCAN_LOCK:
        _SCAN_STATE.update(kw)
        _SCAN_STATE["ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data", "scan_progress.json")
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_SCAN_STATE, f, ensure_ascii=False)
            os.replace(tmp, p)
        except OSError:
            pass


def _scan_worker(params: dict, moneyflow_only: bool):
    try:
        if moneyflow_only:
            _update_scan_state(running=True, kind="moneyflow", stage="全市场资金流",
                               pct=2, done=0, total=0, msg="正在连接资金流数据源…", error="",
                               symbol="", name="")
            def _prog(page, pages, total, got, msg):
                _update_scan_state(stage="全市场资金流", done=page, total=pages,
                                   pct=min(98, int(2 + 96 * page / max(pages, 1))),
                                   sector="资金流", msg=msg or f"已获取 {got} 只")
            flows = fetch_market_moneyflow(
                progress=_prog, fallback_codes=scan_snapshot.symbols(),
                sina_fallback=True)
            n = scan_snapshot.update_moneyflow(flows)
            _update_scan_state(running=False, pct=100, done=n,
                               msg=f"资金流刷新完成，更新 {n} 只标的", error="")
            return
        _update_scan_state(running=True, kind="full", stage="初始化",
                           pct=0, done=0, total=0, msg="正在读取品种列表…", error="",
                           sector="", symbol="", name="")
        def _prog(stage, idx, total, symbol, nm, sector, msg):
            _update_scan_state(
                stage={"scan": "扫描 K 线与关键位", "moneyflow": "全市场资金流",
                       "snapshot": "写入快照与预排序索引"}.get(stage, stage),
                done=idx, total=total, symbol=symbol, name=nm, sector=sector,
                pct=min(97, int((idx / max(total, 1)) * (85 if stage == "scan" else 100)
                                + (0 if stage == "scan" else 85))),
                msg=msg or (f"{sector} · {symbol} {nm}".strip()))
        compute_analyze_all(
            params["data_dir"], params["tf"], params["window"], params["n_zones"],
            params["direction"], sort_by="long", desc=True, save=False,
            write_snapshot=True, enrich_moneyflow=True, progress_cb=_prog,
            source="manual")
        _update_scan_state(running=False, pct=100, msg="全品种汇总与预排序快照已完成", error="")
    except Exception as e:
        _update_scan_state(running=False, pct=100, error=str(e), msg=f"扫描失败：{e}")


@app.route("/api/scan")
def api_scan():
    """全品种汇总分页/排序/筛选：直接读 SQLite 预排序快照（可指定历史 snap_id），毫秒级返回。"""
    sort_key = (request.args.get("sort") or "long").strip().lower()
    desc = request.args.get("desc", "1").lower() not in ("0", "false", "no")
    try:
        page = int(request.args.get("page", 1))
        page_size = int(request.args.get("page_size", 100))
        snap_id = int(request.args.get("snap_id")) if request.args.get("snap_id") else None
    except ValueError:
        page, page_size, snap_id = 1, 100, None
    q = (request.args.get("q") or "").strip()
    filters = request.args.get("filters") or ""
    return jsonify(scan_snapshot.query_page(sort_key, desc, page, page_size, q, filters,
                                            snap_id=snap_id))


@app.route("/api/scan/history")
def api_scan_history():
    """全盘扫描历史快照列表（永久保留，独立于单品种分析历史）。"""
    limit = request.args.get("limit", type=int, default=100)
    offset = request.args.get("offset", type=int, default=0)
    q = (request.args.get("q") or "").strip()
    entries = scan_snapshot.list_history(limit, offset, q)
    stats = scan_snapshot.stats()
    return jsonify({
        "count": scan_snapshot.history_count(q),
        "entries": entries,
        "db_mb": stats.get("db_mb"),
        "latest_id": stats.get("snap_id"),
    })


@app.route("/api/scan/options")
def api_scan_options():
    """前端筛选器选项：品种类型、申万一级/二级板块、排序与筛选字段。"""
    ind = asset_classify.industry_options()
    return jsonify({
        "asset_types": ["股票", "ETF", "LOF"],
        "industries": ind,
        "sort_fields": [{"key": k, "label": v[0], "basis": v[1]}
                        for k, v in SORT_FIELDS.items()],
        "filter_fields": [{"key": k, "label": v[2], "kind": v[1], "hint": v[3]}
                          for k, v in scan_snapshot.FILTER_FIELDS.items()],
    })


@app.route("/api/scan/live")
def api_scan_live():
    """全盘实时监控：实时主力净流入/净占比/现价/涨跌幅 + 最新快照指标，服务端排序筛选分页。"""
    sort_key = (request.args.get("sort") or "main_net").strip().lower()
    desc = request.args.get("desc", "1").lower() not in ("0", "false", "no")
    try:
        page = int(request.args.get("page", 1))
        page_size = int(request.args.get("page_size", 100))
    except ValueError:
        page, page_size = 1, 100
    q = (request.args.get("q") or "").strip()
    filters = request.args.get("filters") or ""
    force = request.args.get("force", "0") in ("1", "true", "yes")
    return jsonify(live_monitor.query(sort_key, desc, page, page_size, q, filters, force=force))


@app.route("/api/scan/live/status")
def api_scan_live_status():
    return jsonify(live_monitor.status())


@app.route("/api/scan/live/save", methods=["POST"])
def api_scan_live_save():
    """将当前实时盘面保存为一份永久历史快照。"""
    sid = live_monitor.save_snapshot(source="live")
    if sid is None:
        return jsonify({"ok": False, "error": "暂无实时数据可保存"}), 400
    return jsonify({"ok": True, "snap_id": sid, "stats": scan_snapshot.stats()})


@app.route("/api/scan/status")
def api_scan_status():
    with _SCAN_LOCK:
        st = dict(_SCAN_STATE)
    st["snapshot"] = scan_snapshot.stats()
    return jsonify(st)


@app.route("/api/scan/stats")
def api_scan_stats():
    return jsonify(scan_snapshot.stats())


@app.route("/api/scan/refresh", methods=["POST"])
def api_scan_refresh():
    """后台启动全量扫描或仅刷新资金流；页面关闭后仍继续运行。"""
    with _SCAN_LOCK:
        if _SCAN_STATE.get("running"):
            return jsonify({"started": False, "running": True, "msg": "已有扫描任务运行中"})
    body = request.get_json(silent=True) or {}
    moneyflow_only = bool(body.get("moneyflow_only"))
    data_dir = get_data_dir()
    if not moneyflow_only and not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    params = {
        "data_dir": data_dir,
        "tf": (body.get("tf") or "D1").strip().upper(),
        "window": int(body.get("window", config.DEFAULT_WINDOW)),
        "n_zones": int(body.get("n_zones", config.DEFAULT_N_ZONES)),
        "direction": (body.get("direction") or "long").strip().lower(),
    }
    if params["direction"] not in DIRECTION_LABELS:
        params["direction"] = "long"
    t = threading.Thread(target=_scan_worker, args=(params, moneyflow_only), daemon=True)
    t.start()
    return jsonify({"started": True, "moneyflow_only": moneyflow_only})


@app.route("/api/analyze_all")
def api_analyze_all():
    """一键分析全部品种，返回汇总（不含完整 K 线/density，仅关键指标）"""
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400

    tf = (request.args.get("tf") or "D1").strip().upper()
    try:
        window = int(request.args.get("window", config.DEFAULT_WINDOW))
    except ValueError:
        window = config.DEFAULT_WINDOW
    try:
        n_zones = int(request.args.get("n_zones", config.DEFAULT_N_ZONES))
    except ValueError:
        n_zones = config.DEFAULT_N_ZONES
    direction = (request.args.get("direction") or "long").strip().lower()
    if direction not in DIRECTION_LABELS:
        direction = "long"
    sort_by = (request.args.get("sort") or "long").strip().lower()
    desc = request.args.get("desc", "1").lower() not in ("0", "false", "no")
    window = max(10, min(window, 500))
    n_zones = max(1, min(n_zones, 8))

    return jsonify(compute_analyze_all(data_dir, tf, window, n_zones, direction,
                                       sort_by=sort_by, desc=desc))


@app.route("/api/sort_fields")
def api_sort_fields():
    """前端排序下拉框的选项定义（与后端排序口径完全一致）。"""
    return jsonify({"fields": [
        {"key": k, "label": v[0], "basis": v[1]} for k, v in SORT_FIELDS.items()
    ]})


@app.route("/api/history")
def api_history():
    """单品种分析历史索引（轻量元数据）；全盘扫描历史走 /api/scan/history。"""
    entries = _read_history_index()
    kind = (request.args.get("kind") or "single").strip().lower()
    if kind != "any":
        entries = [e for e in entries if e.get("kind") == kind]
    limit = request.args.get("limit", type=int, default=_HISTORY_MAX)
    limit = max(1, min(limit, _HISTORY_MAX))
    return jsonify({"count": len(entries), "entries": entries[:limit]})


@app.route("/api/history/latest")
def api_history_latest():
    """最近一次完整分析结果，供页面刷新后恢复。"""
    entries = _read_history_index()
    if not entries:
        return jsonify({"entry": None, "result": None})
    entry = entries[0]
    result = _read_history_result(entry["id"])
    if result is None:
        return jsonify({"entry": None, "result": None})
    return jsonify({"entry": entry, "result": result})


@app.route("/api/history/<hid>")
def api_history_entry(hid):
    if not _hist_id_valid(hid):
        return jsonify({"error": "无效的记录 ID"}), 400
    entries = _read_history_index()
    entry = next((e for e in entries if e["id"] == hid), None)
    if not entry:
        return jsonify({"error": "记录不存在"}), 404
    result = _read_history_result(hid)
    if result is None:
        return jsonify({"error": "记录数据丢失"}), 404
    return jsonify({"entry": entry, "result": result})


@app.route("/api/history/clear", methods=["POST"])
def api_history_clear():
    with _history_lock:
        entries = _read_history_index()
        for e in entries:
            try:
                os.remove(os.path.join(_HISTORY_DIR, e["id"] + ".json"))
            except OSError:
                pass
        _write_history_index([])
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# 获取最新数据：后台异步下载官方 10 日增量并合并，避免 HTTP 请求超时
# ---------------------------------------------------------------------------
_update_lock = threading.Lock()
_update_state = {"running": False, "stage": "", "pct": 0, "msg": "",
                 "result": None, "error": None}


def _run_update_worker(data_dir: str):
    """在后台线程里跑增量更新，把进度写到 _update_state。"""
    import subprocess
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "scripts", "update_latest.py")
    env = os.environ.copy()
    env["SR_DATA_DIR"] = data_dir
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, script],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=env,
        )
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict) and "stage" in ev:
                    with _update_lock:
                        _update_state["stage"] = ev.get("stage", "")
                        _update_state["pct"] = ev.get("pct", 0)
                        _update_state["msg"] = ev.get("msg", "")
            except ValueError:
                # 更新结果行：更新结果: {...}
                if line.startswith("更新结果:"):
                    try:
                        _update_state["result"] = json.loads(line.split(":", 1)[1].strip())
                    except ValueError:
                        pass
                elif "更新失败" in line or "Traceback" in line:
                    _update_state["error"] = line[:500]
    except Exception as e:
        _update_state["error"] = f"启动更新失败: {e}"
    finally:
        if proc is not None:
            proc.wait()
            if proc.returncode != 0 and not _update_state["error"]:
                _update_state["error"] = f"更新进程退出码 {proc.returncode}"
        with _update_lock:
            _update_state["running"] = False
            if _update_state["result"] is not None:
                _update_state["pct"] = 100
                _update_state["stage"] = "done"
                _update_state["msg"] = "更新完成"


@app.route("/api/update_data", methods=["POST"])
def api_update_data():
    with _update_lock:
        if _update_state["running"]:
            return jsonify({"error": "更新正在进行中"}), 409
        data_dir = get_data_dir()
        if not data_dir or not os.path.isdir(data_dir):
            return jsonify({"error": "请先选择有效的数据文件夹"}), 400
        # 检查 API Key 是否可用
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "_ul", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "scripts", "update_latest.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not mod.get_api_key():
                return jsonify({"error": "未配置 API Key，请在项目根目录创建 .hithink_key.txt "
                                        "或设置环境变量 HITHINK_FINANCE_API_KEY"}), 400
        except Exception:
            pass  # 检查失败不阻塞，让 worker 报错
        _update_state.update({"running": True, "stage": "start", "pct": 0,
                               "msg": "准备中…", "result": None, "error": None})
    t = threading.Thread(target=_run_update_worker, args=(data_dir,), daemon=True)
    t.start()
    return jsonify({"ok": True, "started": True})


@app.route("/api/update_status")
def api_update_status():
    with _update_lock:
        # 进度事件从子进程解析后需要同步到这里，简单起见直接读共享 dict
        state = dict(_update_state)
    return jsonify(state)


@app.route("/api/daily_job/scheduler")
def api_daily_job_scheduler():
    """内置调度器状态：是否启用、下次触发时间、今天是否已执行。"""
    now = datetime.now()
    st = _read_daily_status()
    today = now.strftime("%Y-%m-%d")
    fired = _daily_sched_state.get("fired", "")
    return jsonify({
        "enabled": _DAILY_SCHED_ENABLED,
        "schedule": f"工作日 { _DAILY_SCHED_HOUR:02d}:{_DAILY_SCHED_MINUTE:02d} 自动执行",
        "host_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "fired_today": fired == today,
        "last_fired": fired,
        "last_status": {"date": st.get("date"), "ts": st.get("ts"), "ok": st.get("ok"),
                        "message": st.get("message")},
        "launchd_note": "launchd 开机自启可用时与服务内置调度器并存，靠日期幂等去重",
    })


@app.route("/api/daily_job/status")
def api_daily_job_status():
    """每日自动更新/汇总的最新状态，供概览面板展示。"""
    try:
        with open(_DAILY_STATUS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {"ok": None, "ts": None, "message": "尚未执行过自动汇总"}
    data["snapshot"] = scan_snapshot.stats()
    return jsonify(data)


_daily_run_lock = threading.Lock()
_daily_run_state = {"running": False}


def _run_daily_job_worker():
    """执行每日任务脚本。输出落盘到 logs/daily.out.log，便于事后核对进度。"""
    script = os.path.join(_PROJECT_ROOT, "scripts", "daily_job.py")
    logs = os.path.join(_PROJECT_ROOT, "logs")
    out = None
    try:
        os.makedirs(logs, exist_ok=True)
        out = open(os.path.join(logs, "daily.out.log"), "a", encoding="utf-8")
    except OSError:
        out = None
    try:
        subprocess.run([sys.executable, script, "--auto"], cwd=_PROJECT_ROOT,
                       stdout=out or subprocess.DEVNULL,
                       stderr=subprocess.STDOUT if out else subprocess.DEVNULL,
                       timeout=3600)
    except Exception as e:
        try:
            with open(os.path.join(logs, "daily.err.log"), "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} 每日任务异常: {e}\n")
        except OSError:
            pass
    finally:
        if out:
            try:
                out.close()
            except OSError:
                pass
        with _daily_run_lock:
            _daily_run_state["running"] = False


@app.route("/api/daily_job/run", methods=["POST"])
def api_daily_job_run():
    """手动触发一次「更新+汇总+通知」，与定时任务走同一脚本。"""
    with _daily_run_lock:
        if _daily_run_state["running"]:
            return jsonify({"error": "自动汇总正在进行中"}), 409
        _daily_run_state["running"] = True
    threading.Thread(target=_run_daily_job_worker, daemon=True).start()
    return jsonify({"ok": True, "started": True})


# ---------------------------------------------------------------------------
# 服务内置每日调度器（launchd 失效时的兜底）
# launchd（开机自启 + 每日 16:00 任务）在部分受限环境下会整体无法注册新 job
# （bootstrap/load/submit 统一返回 errno 5）。服务本身是长期运行的，
# 因此由服务自己承担调度职责，保证「交易日 16:00 自动更新+汇总+通知」不中断。
# 与 launchd 并存时通过状态文件里的日期做幂等去重，不会重复执行。
# ---------------------------------------------------------------------------
_DAILY_SCHED_ENABLED = os.environ.get("SR_DAILY_SCHED", "1") not in ("0", "false", "no")
_DAILY_SCHED_HOUR = int(os.environ.get("SR_DAILY_HOUR", "16"))
_DAILY_SCHED_MINUTE = int(os.environ.get("SR_DAILY_MINUTE", "5"))
_daily_sched_state = {"thread": None, "last_check": "", "fired": ""}


def _is_trading_day(dt) -> bool:
    """周一至周五视为交易日（不含节假日日历）。"""
    return dt.weekday() < 5


def _daily_scheduler_loop():
    """每分钟检查一次：到达设定时间且当天尚未执行过 → 触发每日任务。"""
    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            # 触发条件：工作日 + 已过触发时间点（当天任意时刻都可以补跑），
            # 这样即使服务在 16:00 没运行、晚些时候才启动，也能把当天任务补上。
            if (_DAILY_SCHED_ENABLED and _is_trading_day(now)
                    and (now.hour > _DAILY_SCHED_HOUR
                         or (now.hour == _DAILY_SCHED_HOUR and now.minute >= _DAILY_SCHED_MINUTE))
                    and _daily_sched_state["fired"] != today):
                # 幂等：若当天状态文件里已有今天且成功，则跳过
                st = _read_daily_status()
                if st.get("date") == today and st.get("ok"):
                    _daily_sched_state["fired"] = today
                else:
                    # 启动 90 秒内不补跑：服务刚起来时先让网页可用
                    started = _daily_sched_state.get("started_at", 0)
                    if time.time() - started < 90:
                        pass
                    else:
                        with _daily_run_lock:
                            if not _daily_run_state["running"]:
                                _daily_run_state["running"] = True
                                _daily_sched_state["fired"] = today
                                threading.Thread(target=_run_daily_job_worker, daemon=True).start()
                                _log_daily_sched(f"已触发每日自动汇总 {now:%Y-%m-%d %H:%M}")
        except Exception:
            pass
        time.sleep(30)


def _log_daily_sched(msg: str):
    try:
        logs = os.path.join(_PROJECT_ROOT, "logs")
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, "daily_sched.log"), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def start_daily_scheduler():
    """启动内置调度器（幂等）。"""
    if not _DAILY_SCHED_ENABLED:
        return
    if _daily_sched_state["thread"] is not None:
        return
    t = threading.Thread(target=_daily_scheduler_loop, daemon=True, name="daily-sched")
    t.start()
    _daily_sched_state["thread"] = t
    # 记录启动时刻：启动后 90 秒内不补跑，避免刚启动就触发重活
    _daily_sched_state["started_at"] = time.time()
    _log_daily_sched("服务内置每日调度器已启动")


# ---------------------------------------------------------------------------
# 服务器状态 / 网页端重启、关闭
# 真正的杀进程/拉起逻辑放在独立脚本 scripts/server_ctl.py，
# 避免"在处理请求的子进程里杀掉自己"导致重启流程中断。
# ---------------------------------------------------------------------------
def _autostart_status() -> dict:
    label = "com.densitysr.server"
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    installed = os.path.exists(plist)
    running = False
    if installed:
        try:
            out = subprocess.check_output(["launchctl", "list"], text=True, timeout=5)
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3 and parts[2] == label:
                    running = parts[0] != "-"
        except Exception:
            pass
    return {"installed": installed, "plist": plist, "running": running}


@app.route("/api/server/status")
def api_server_status():
    uptime = int(time.time() - _BOOT_TIME)
    h, rem = divmod(uptime, 3600)
    m, s = divmod(rem, 60)
    return jsonify({
        "status": "running",
        "pid": os.getpid(),
        "uptime_sec": uptime,
        "uptime_text": f"{h}小时{m}分{s}秒",
        "python": sys.version.split()[0],
        "autostart": _autostart_status(),
        "daily": _read_daily_status(),
    })


def _read_daily_status() -> dict:
    try:
        with open(_DAILY_STATUS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _spawn_server_ctl(action: str):
    ctl = os.path.join(_PROJECT_ROOT, "scripts", "server_ctl.py")
    logs = os.path.join(_PROJECT_ROOT, "logs")
    try:
        os.makedirs(logs, exist_ok=True)
    except OSError:
        pass
    # 用真实文件句柄而不是 DEVNULL：部分受限环境无法打开 /dev/null
    fh = open(os.path.join(logs, "server_ctl.log"), "a", encoding="utf-8")
    try:
        subprocess.Popen([sys.executable, ctl, action], cwd=_PROJECT_ROOT,
                         stdout=fh, stderr=subprocess.STDOUT,
                         start_new_session=True)
    finally:
        fh.close()


@app.route("/api/server/stop", methods=["POST"])
def api_server_stop():
    _spawn_server_ctl("stop")
    return jsonify({"ok": True, "message": "服务将在 1 秒后关闭"})


@app.route("/api/server/restart", methods=["POST"])
def api_server_restart():
    _spawn_server_ctl("restart")
    return jsonify({"ok": True, "message": "服务将在 1 秒后重启"})


# ---------------------------------------------------------------------------
# 指标工作台：在线同花顺公式编辑/校对、收藏夹、行业板块、按范围试跑
# ---------------------------------------------------------------------------
@app.route("/workbench")
def workbench_page():
    return render_template("workbench.html")


@app.route("/design-gallery/home")
def design_gallery_home():
    """主页重设计 · 20 种可视化方案对比页（供用户选择后实施）"""
    from flask import send_from_directory
    return send_from_directory(os.path.join(_PROJECT_ROOT, "design_gallery"), "home.html")


@app.route("/api/ui/kline_styles")
def api_ui_kline_styles():
    """K 线图样式方案列表（设计对比页与实际页面共用同一份定义）。"""
    from src import kline_styles
    return jsonify({"ok": True, "styles": kline_styles.list_styles(),
                    "default": kline_styles.DEFAULT_STYLE})


@app.route("/api/ui/prefs", methods=["GET", "POST"])
def api_ui_prefs():
    """界面偏好：主页布局 / K 线样式方案。

    GET  返回当前生效的偏好；
    POST 合并更新（例如在设计对比页点「选用」后调用），立即生效。
    """
    from src import ui_prefs
    if request.method == "GET":
        return jsonify({"ok": True, "prefs": ui_prefs.get_prefs(),
                        "options": ui_prefs.dimension_options()})
    body = request.get_json(silent=True) or {}
    patch = body.get("prefs") if isinstance(body.get("prefs"), dict) else body
    allowed = set(ui_prefs.DEFAULTS) | set(ui_prefs.DIMENSIONS)
    patch = {k: v for k, v in (patch or {}).items() if k in allowed}
    if not patch:
        return jsonify({"error": "没有可更新的偏好字段"}), 400
    prefs = ui_prefs.update_prefs(patch)
    return jsonify({"ok": True, "prefs": prefs, "applied": True})


@app.route("/api/ui/prefs/reset", methods=["POST"])
def api_ui_prefs_reset():
    from src import ui_prefs
    return jsonify({"ok": True, "prefs": ui_prefs.reset_prefs()})


@app.route("/design-gallery/kline2")
def design_gallery_kline2():
    """单品种 K 线图 · 20 种新方案对比页（可一键应用，立即生效）"""
    from flask import send_from_directory
    return send_from_directory(os.path.join(_PROJECT_ROOT, "design_gallery"), "kline2.html")


@app.route("/design-gallery/home2")
def design_gallery_home2():
    """主页布局重设计 · 第二轮 20 种方案对比页"""
    from flask import send_from_directory
    return send_from_directory(os.path.join(_PROJECT_ROOT, "design_gallery"), "home2.html")


@app.route("/design-gallery/kline")
def design_gallery_kline():
    """单品种 K 线图重设计 · 20 种方案对比页"""
    from flask import send_from_directory
    return send_from_directory(os.path.join(_PROJECT_ROOT, "design_gallery"), "kline.html")


@app.route("/api/workbench/indicators")
def api_wb_indicators():
    from src import workbench as wb
    return jsonify({"indicators": wb.list_indicators()})


@app.route("/api/workbench/validate", methods=["POST"])
def api_wb_validate():
    from src import workbench as wb
    body = request.get_json(silent=True) or {}
    return jsonify(wb.validate_source(body.get("source") or ""))


@app.route("/api/workbench/indicators/<iid>", methods=["POST"])
def api_wb_save_indicator(iid):
    from src import workbench as wb
    body = request.get_json(silent=True) or {}
    return jsonify(wb.save_indicator(iid, **{k: body.get(k) for k in ("source", "params", "name", "kind") if k in body}))


@app.route("/api/workbench/indicators/new", methods=["POST"])
def api_wb_new_indicator():
    from src import workbench as wb
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "请输入指标名称"}), 400
    iid = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]", "_", name)
    return jsonify(wb.save_indicator(iid, source=body.get("source") or "// 新指标\nCLOSE: CLOSE, colorblue;\n",
                                     name=name, kind=body.get("kind") or "subchart"))


@app.route("/api/workbench/indicators/<iid>", methods=["DELETE"])
def api_wb_del_indicator(iid):
    from src import workbench as wb
    return jsonify(wb.delete_indicator(iid))


@app.route("/api/workbench/favorites")
def api_wb_favorites():
    from src import workbench as wb
    return jsonify({"symbols": wb.get_favorites(), "names": wb.stock_names()})


@app.route("/api/workbench/favorites", methods=["POST"])
def api_wb_save_favorites():
    from src import workbench as wb
    body = request.get_json(silent=True) or {}
    return jsonify({"symbols": wb.set_favorites(body.get("symbols") or [])})


@app.route("/api/workbench/industries")
def api_wb_industries():
    from src import workbench as wb
    return jsonify(wb.get_industries())


@app.route("/api/workbench/kline")
def api_wb_kline():
    """一次返回最多 3 年（约 730 根）日线，前端默认显示近 1 年并支持缩放。"""
    from src import workbench as wb
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    symbol = (request.args.get("symbol") or "").strip()
    tf = (request.args.get("tf") or "D1").strip().upper()
    bars = request.args.get("bars", type=int, default=730)
    bars = max(60, min(bars, 1229))
    try:
        df, live_ok = load_live_kline(data_dir, symbol, tf,
                                      force=request.args.get("force") in ("1", "true"))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    names = wb.stock_names()
    return jsonify({
        "symbol": symbol, "name": names.get(symbol, symbol), "tf": tf,
        "live": live_ok, "total_bars": len(df), "kline": wb.kline_payload(df, bars=bars),
    })


@app.route("/api/workbench/preview", methods=["POST"])
def api_wb_preview():
    """单标的实时预览：输入代码/名称后直接显示当前指标的 K 线 + 主/副图，不走批量试跑。"""
    from src import workbench as wb
    from src.local_data_loader import load_kline
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    body = request.get_json(silent=True) or {}
    symbol = (body.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"error": "请输入标的代码"}), 400
    ind_id = (body.get("indicator") or "").strip()
    indicator = wb.get_indicator(ind_id)
    if not indicator:
        return jsonify({"error": "指标不存在"}), 404
    tf = (body.get("tf") or "D1").strip().upper()
    bars = max(60, min(int(body.get("bars") or 730), 1229))
    source = body.get("source")
    if source is not None:
        v = wb.validate_source(source)
        if not v["ok"]:
            return jsonify({"error": "公式校对未通过", "errors": v["errors"]}), 400
    try:
        df, live_ok = load_live_kline(data_dir, symbol, tf,
                                      force=bool(body.get("force")))
    except FileNotFoundError:
        return jsonify({"error": f"无本地数据：{symbol}"}), 404
    # 多指标多面板：body.indicators 里的每个指标各出一个面板，
    # 其中 trial=False 的指标（如「最低最高」）只出副图面板、不参与试跑。
    ind_ids = body.get("indicators") or []
    if isinstance(ind_ids, str):
        ind_ids = [x for x in re.split(r"[,，\s]+", ind_ids) if x]
    panels_spec = []
    for xi in ind_ids:
        xi = str(xi).strip()
        if not xi:
            continue
        meta = wb.get_indicator(xi)
        if meta:
            panels_spec.append(meta)
    if not panels_spec or indicator["id"] not in [p["id"] for p in panels_spec]:
        panels_spec.insert(0, indicator)

    panels = []
    for meta in panels_spec:
        src = (source or indicator["source"]) if meta["id"] == indicator["id"] else meta["source"]
        ev = wb.evaluate_formula(src, df, bars=bars)
        if not ev["ok"]:
            panels.append({"id": meta["id"], "name": meta["name"], "kind": meta["kind"],
                           "trial": meta.get("trial", True), "error": True,
                           "errors": ev["errors"][:3], "series": [], "signals": [],
                           "reference_lines": []})
            continue
        panels.append({
            "id": meta["id"], "name": meta["name"], "kind": meta["kind"],
            "trial": meta.get("trial", True), "error": False,
            "series": ev["series"], "signals": ev["signals"],
            "reference_lines": ev["reference_lines"],
        })
    good = [p for p in panels if not p["error"]]
    if not good:
        return jsonify({"error": "公式求值失败", "errors": panels[0].get("errors", [])[:3]}), 400
    primary = {
        "symbol": symbol, "name": wb.stock_names().get(symbol, symbol), "tf": tf,
        "live": live_ok,
        "kline": wb.kline_payload(df, bars=bars),
        "panels": panels,
        # 兼容字段：第一个成功面板作为主面板
        "series": good[0]["series"], "signals": good[0]["signals"],
        "reference_lines": good[0]["reference_lines"],
    }
    return jsonify({"ok": True, "kind": indicator["kind"], "indicator": indicator["id"],
                    "live": live_ok, "primary": primary})


def _wb_trial_context(body: dict):
    """解析试跑请求，返回 (data_dir, indicator, symbols, tf, bars, source, scope, error)。

    body.indicators 可传多个指标 ID（多选联合试跑）；body.indicator 为主指标。
    """
    from src import workbench as wb
    data_dir = get_data_dir()
    if not data_dir:
        return None, None, None, None, None, None, None, ("请先选择数据文件夹", 400), None
    ind_id = (body.get("indicator") or "").strip()
    indicator = wb.get_indicator(ind_id)
    if not indicator:
        return None, None, None, None, None, None, None, ("指标不存在", 404), None
    tf = (body.get("tf") or "D1").strip().upper()
    bars = max(60, min(int(body.get("bars") or 730), 1229))
    source = body.get("source")
    if source is not None:
        v = wb.validate_source(source)
        if not v["ok"]:
            return None, None, None, None, None, None, None, ("公式校对未通过", 400), None
    avail = list_instruments(data_dir)
    scope = body.get("scope") or {}
    symbols = wb.resolve_symbols(scope, avail)
    if not symbols:
        return None, None, None, None, None, None, None, ("试跑范围为空（请检查输入代码、收藏夹或行业选择）", 400), None
    # 其余勾选指标（多选联合试跑）；trial=False 的不参与试跑
    extra_ids = body.get("indicators") or []
    if isinstance(extra_ids, str):
        extra_ids = [x for x in re.split(r"[,，\s]+", extra_ids) if x]
    extras = []
    for x in extra_ids:
        xi = str(x).strip()
        if not xi or xi == indicator["id"]:
            continue
        ex = wb.get_indicator(xi)
        if ex and ex.get("trial", True):
            extras.append(ex)
    return data_dir, indicator, symbols, tf, bars, source, scope, None, extras


def _trial_scope_label(scope: dict | None) -> str:
    from src import workbench as wb
    label = wb.SCOPE_LABELS.get((scope or {}).get("mode", ""), "自定义范围")
    if (scope or {}).get("name"):
        label += " · " + str(scope["name"])
    return label


def _trial_source_hashes(indicator: dict, source: str | None, extras: list[dict]) -> dict:
    from src import trial_history
    out = {indicator["id"]: trial_history.source_hash(source or indicator["source"])}
    for ex in extras:
        out[ex["id"]] = trial_history.source_hash(ex["source"])
    return out


def _archive_trial(result: dict, sink: dict, scope: dict, tf: str, bars: int, hashes: dict) -> str | None:
    """试跑完成后自动存档（元数据 + 结果 + 信号事件），失败不影响主流程。"""
    from src import trial_history
    return trial_history.save_trial(
        result, sink=sink, scope={**scope, "label": _trial_scope_label(scope)},
        tf=tf, bars=bars, source_hashes=hashes,
    )


def _trial_task_context(body: dict):
    """解析试跑请求并组装后台任务上下文。"""
    data_dir, indicator, symbols, tf, bars, source, scope, err, extras = _wb_trial_context(body)
    if err:
        return None, err
    hashes = _trial_source_hashes(indicator, source, extras)
    ctx = {
        "data_dir": data_dir, "indicator": indicator, "symbols": symbols,
        "tf": tf, "bars": bars, "source": source, "scope": scope or {},
        "extras": extras, "hashes": hashes,
        "scope_label": _trial_scope_label(scope),
        "archive_fn": lambda result, sink: _archive_trial(result, sink, scope, tf, bars, hashes),
    }
    return ctx, None


def _submit_trial_task(body: dict):
    from src import trial_tasks as tt
    ctx, err = _trial_task_context(body)
    if err:
        return None, err
    return tt.submit(ctx, archive_fn=ctx["archive_fn"]), None


@app.route("/api/workbench/trial/tasks", methods=["POST"])
def api_wb_trial_tasks_submit():
    """提交后台试跑任务：立即返回 task_id，页面关闭不影响执行。"""
    out, err = _submit_trial_task(request.get_json(silent=True) or {})
    if err:
        return jsonify({"error": err[0]}), err[1]
    return jsonify({"ok": True, **out})


@app.route("/api/workbench/trial/tasks", methods=["GET"])
def api_wb_trial_tasks_list():
    """查询全部后台任务进度（轻量摘要，不含完整结果）。"""
    from src import trial_tasks as tt
    return jsonify(tt.list_tasks())


@app.route("/api/workbench/trial/tasks/clear", methods=["POST"])
def api_wb_trial_tasks_clear():
    from src import trial_tasks as tt
    return jsonify({"ok": True, "deleted": tt.clear_finished()})


@app.route("/api/workbench/trial/tasks/<tid>", methods=["GET"])
def api_wb_trial_task_detail(tid):
    from src import trial_tasks as tt
    t = tt.get_task(tid)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"ok": True, "task": t})


@app.route("/api/workbench/trial/tasks/<tid>/result", methods=["GET"])
def api_wb_trial_task_result(tid):
    """取回已完成任务的完整试跑结果（重开页面后恢复现场）。"""
    from src import trial_tasks as tt
    t = tt.get_task(tid, with_result=True)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"ok": True, "task": t, "result": t.get("result")})


@app.route("/api/workbench/trial/tasks/<tid>/cancel", methods=["POST"])
def api_wb_trial_task_cancel(tid):
    from src import trial_tasks as tt
    return jsonify(tt.cancel(tid))


@app.route("/api/workbench/trial/tasks/<tid>", methods=["DELETE"])
def api_wb_trial_task_delete(tid):
    from src import trial_tasks as tt
    return jsonify({"ok": tt.delete(tid)})


@app.route("/api/workbench/trial", methods=["POST"])
def api_wb_trial():
    """兼容同步接口：走后台任务管理器并等待其完成。"""
    from src import trial_tasks as tt
    out, err = _submit_trial_task(request.get_json(silent=True) or {})
    if err:
        return jsonify({"error": err[0]}), err[1]
    tid = out["task"]["id"]
    deadline = time.time() + 1800
    while time.time() < deadline:
        t = tt.get_task(tid, with_result=True)
        if not t:
            return jsonify({"error": "任务丢失"}), 500
        if t["status"] in ("done", "error", "cancelled"):
            if t["status"] != "done":
                return jsonify({"error": t.get("error") or "任务已取消"}), 500
            return jsonify(t.get("result") or {})
        time.sleep(0.12)
    return jsonify({"error": "试跑超时"}), 504


@app.route("/api/workbench/trial/stream", methods=["POST"])
def api_wb_trial_stream():
    """兼容流式接口：NDJSON 订阅后台任务的 start / progress / done。
    客户端断开不会中断后台任务本身。
    """
    from src import trial_tasks as tt
    out, err = _submit_trial_task(request.get_json(silent=True) or {})
    if err:
        return jsonify({"error": err[0]}), err[1]
    tid = out["task"]["id"]

    def _gen():
        sent_start = False
        last_done = -1
        deadline = time.time() + 3600
        while time.time() < deadline:
            t = tt.get_task(tid)
            if not t:
                yield json.dumps({"event": "error", "message": "任务不存在"}, ensure_ascii=False) + "\n"
                return
            st = t["status"]
            if st in ("queued", "running") and not sent_start:
                yield json.dumps({"event": "start", "total": t["total"],
                                  "scope": t["scope_label"]}, ensure_ascii=False) + "\n"
                sent_start = True
            if st in ("queued", "running") and t["done"] != last_done:
                last_done = t["done"]
                yield json.dumps({"event": "progress", "stage": t["stage"],
                                  "done": t["done"], "total": t["total"],
                                  "symbol": t["symbol"], "name": t["name"],
                                  "sector": t["sector"], "kind": t["kind"],
                                  "ok": t["ok"], "message": t["message"]},
                                 ensure_ascii=False, default=str) + "\n"
            if st == "done":
                full = tt.get_task(tid, with_result=True)
                yield json.dumps({"event": "done", "result": full.get("result") or {}},
                                 ensure_ascii=False, default=str) + "\n"
                return
            if st in ("error", "cancelled", "interrupted"):
                yield json.dumps({"event": "error", "message": t.get("error") or t.get("message") or st},
                                 ensure_ascii=False) + "\n"
                return
            time.sleep(0.15)

    return Response(stream_with_context(_gen()), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# 试跑历史查询 + 信号可靠性回测
# ---------------------------------------------------------------------------
@app.route("/api/workbench/trial/db_stats")
def api_wb_trial_db_stats():
    from src import trial_history
    return jsonify(trial_history.db_stats())


@app.route("/api/workbench/trial/history")
def api_wb_trial_history():
    from src import trial_history
    return jsonify(trial_history.list_trials(
        indicator=request.args.get("indicator") or None,
        q=request.args.get("q") or None,
        limit=request.args.get("limit", type=int) or 50,
    ))


@app.route("/api/workbench/trial/history/<tid>")
def api_wb_trial_history_entry(tid):
    """读取试跑存档；带 page/page_size 时走 SQLite 按需查询，只返回当前页。"""
    from src import trial_history
    paged = any(k in request.args for k in ("page", "page_size", "q", "sig", "sort", "direction"))
    if paged:
        q = trial_history.query_results(
            tid,
            page=request.args.get("page", type=int) or 1,
            page_size=request.args.get("page_size", type=int) or 100,
            q=request.args.get("q") or None,
            sig=request.args.get("sig") or None,
            sort=request.args.get("sort") or None,
            direction=request.args.get("direction") or "asc",
        )
        if not q:
            return jsonify({"error": "试跑记录不存在"}), 404
        entry = trial_history.get_trial(tid, include_results=False, include_events=False)
        return jsonify({"meta": entry["meta"], "results": q["rows"],
                        "total": q["total"], "page": q["page"],
                        "page_size": q["page_size"], "paged": True})
    ev_limit = request.args.get("event_limit", type=int)
    inc_events = (request.args.get("events", "1") not in ("0", "false")) and ev_limit != 0
    inc_results = request.args.get("results", request.args.get("include_results", "1")) not in ("0", "false")
    rec = trial_history.get_trial(
        tid, include_results=inc_results, include_events=inc_events,
        result_limit=request.args.get("result_limit", type=int), event_limit=ev_limit,
    )
    if not rec:
        return jsonify({"error": "试跑记录不存在"}), 404
    return jsonify(rec)


@app.route("/api/workbench/trial/history/<tid>", methods=["DELETE"])
def api_wb_trial_history_delete(tid):
    from src import trial_history
    return jsonify({"ok": trial_history.delete_trial(tid)})


@app.route("/api/workbench/trial/history/clear", methods=["POST"])
def api_wb_trial_history_clear():
    from src import trial_history
    return jsonify({"ok": True, "deleted": trial_history.clear_trials()})


def _bt_params(body: dict) -> dict:
    def _flist(key):
        v = body.get(key)
        if v is None or v == "" or v == []:
            return None
        if isinstance(v, str):
            v = re.split(r"[,，\s]+", v)
        return [str(x).strip() for x in v if str(x).strip()]

    def _ilist(key, default):
        v = body.get(key)
        if v is None or v == "" or v == []:
            return default
        if isinstance(v, str):
            v = re.split(r"[,，\s]+", v)
        try:
            return [int(float(x)) for x in v if str(x).strip()]
        except (TypeError, ValueError):
            return default

    def _num(key):
        v = body.get(key)
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out = {
        "horizons": tuple(_ilist("horizons", [3, 5, 10, 20])),
        "main_horizon": int(body["main_horizon"]) if str(body.get("main_horizon") or "").isdigit() else None,
        "entry": "close" if body.get("entry") == "close" else "next_open",
        "tp": _num("tp"), "sl": _num("sl"),
        "cooldown": int(body.get("cooldown", 5) or 0),
        "kinds": _flist("kinds"),
        "indicators": _flist("indicators"),
        "instruments": _flist("instruments"),
        "start_date": (body.get("start_date") or "").strip() or None,
        "end_date": (body.get("end_date") or "").strip() or None,
        "max_trades": max(100, min(20000, int(body.get("max_trades") or 4000))),
    }
    return out


@app.route("/api/workbench/trial/history/<tid>/backtest", methods=["POST"])
def api_wb_trial_history_backtest(tid):
    """回测某一条试跑历史记录里捕获的信号。"""
    from src import signal_backtest as sb, trial_history
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    body = request.get_json(silent=True) or {}
    try:
        rep = sb.backtest_history(tid, data_dir, **_bt_params(body))
        if not rep.get("ok", True):
            return jsonify(rep), 404
        meta = {"history_id": tid, "kind": "history", "title": sb.extract_events_from_history(tid)[1].get("indicator_name", ""),
                "valid_trades": rep["summary"]["valid_trades"]}
        rid = trial_history.save_backtest_report(meta, rep) if body.get("save", True) else None
        rep["report_id"] = rid
        return jsonify({"ok": True, "report": rep, "report_id": rid})
    except Exception as e:
        return jsonify({"error": f"回测失败: {e}"}), 500


@app.route("/api/workbench/backtest", methods=["POST"])
def api_wb_backtest():
    """信号可靠性回测：指定 history_id 回测历史存档，或按当前指标+范围直接回测全历史信号。"""
    from src import signal_backtest as sb, trial_history
    data_dir = get_data_dir()
    if not data_dir:
        return jsonify({"error": "请先选择数据文件夹"}), 400
    body = request.get_json(silent=True) or {}
    params = _bt_params(body)
    try:
        tid = (body.get("history_id") or "").strip()
        if tid:
            rep = sb.backtest_history(tid, data_dir, **params)
            if not rep.get("ok", True):
                return jsonify(rep), 404
            meta = {"history_id": tid, "kind": "history",
                    "title": sb.extract_events_from_history(tid)[1].get("indicator_name", ""),
                    "valid_trades": rep["summary"]["valid_trades"]}
        else:
            ctx_body = {**body, "bars": body.get("bars") or 1229}
            data_dir, indicator, symbols, tf, bars, source, scope, err, extras = _wb_trial_context(ctx_body)
            if err:
                return jsonify({"error": err[0]}), err[1]
            rep = sb.backtest_formula(data_dir, indicator, symbols, source=source,
                                      tf=tf, bars=bars, extra_indicators=extras, **params)
            meta = {"history_id": "", "kind": "formula",
                    "title": indicator["name"] + (" 等" if extras else ""),
                    "scope": _trial_scope_label(scope), "tf": tf,
                    "valid_trades": rep["summary"]["valid_trades"]}
        rid = trial_history.save_backtest_report(meta, rep) if body.get("save", True) else None
        rep["report_id"] = rid
        return jsonify({"ok": True, "report": rep, "report_id": rid})
    except Exception as e:
        return jsonify({"error": f"回测失败: {e}"}), 500


@app.route("/api/workbench/backtest/history")
def api_wb_backtest_history():
    from src import trial_history
    return jsonify(trial_history.list_backtests(limit=request.args.get("limit", type=int) or 30))


@app.route("/api/workbench/backtest/history/<bid>")
def api_wb_backtest_history_entry(bid):
    from src import trial_history
    rec = trial_history.get_backtest(bid)
    if not rec:
        return jsonify({"error": "回测报告不存在"}), 404
    return jsonify(rec)


@app.route("/api/workbench/backtest/history/<bid>", methods=["DELETE"])
def api_wb_backtest_history_delete(bid):
    from src import trial_history
    return jsonify({"ok": trial_history.delete_backtest(bid)})


@app.route("/api/workbench/universe")
def api_wb_universe():
    """返回当前数据目录可用品种与全盘/全ETF/全LOF数量（供范围计数）。"""
    from src import workbench as wb
    data_dir = get_data_dir()
    avail = list_instruments(data_dir) if data_dir else {}
    names = wb.stock_names()
    counts = {"all": len(avail), "all_stock": 0, "all_etf": 0, "all_lof": 0}
    for s in avail:
        k = wb.instrument_kind(s, names.get(s, ""))
        counts["all_" + {"A股": "stock", "ETF": "etf", "LOF": "lof"}[k]] += 1
    return jsonify({"symbols": list(avail.keys()), "counts": counts})


@app.route("/api/workbench/freshness")
def api_wb_freshness():
    """数据新鲜度说明：本地官方 dump（T+1）与实时补齐后的最新交易日。"""
    from src import workbench as wb
    from src.live_kline import fetch_realtime_quotes
    data_dir = get_data_dir()
    out = {"local_latest": "", "live_latest": "", "quote_time": "", "daily_job": None}
    if data_dir:
        try:
            df = load_kline(data_dir, "000001", "D1")
            out["local_latest"] = str(df["date"].iloc[-1])[:10]
        except Exception:
            pass
        q = fetch_realtime_quotes(["000001"]).get("000001")
        if q:
            out["live_latest"] = q["date"]
            out["quote_time"] = f'{q["date"]} {q["time"]}'
    try:
        with open(_DAILY_STATUS_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        out["daily_job"] = {"date": st.get("date"), "ts": st.get("ts"), "message": st.get("message")}
    except (OSError, ValueError):
        pass
    return jsonify(out)


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "data_dir": get_data_dir()})


# ---------------------------------------------------------------------------
# 云端数据同步 / 增量补丁（仅当设置 SR_CLOUD_SYNC_TOKEN 时启用）
# 单端口云端发布有单次上传体积上限，通过带令牌的 HTTP 双向通道做：
#   - manifest：查询沙箱文件清单（大小、mtime、按需 MD5）
#   - file    ：查询单个文件指纹 / 下载小文件
#   - patch   ：tar.gz 增量补丁（含 .delete_manifest 删除指令）
#   - reload  ：Python 源码补丁后进程自重启，模板/静态文件写入即生效
#   - ui      ：网页版文件查询与校验面板
# ---------------------------------------------------------------------------
_SYNC_DIRS = ("data/", "ths_data/", ".analysis_history/", "templates/", "static/", "src/", "scripts/")
_SYNC_FILES = frozenset((
    "app.py", "config.py", "requirements.txt", "README.md", "LICENSE",
    "STRATEGY_MARTIN.md", "notify_config.example.json", ".gitignore", ".gitattributes",
))
_SYNC_SECRET = frozenset((".hithink_key.txt", "notify_config.json", ".data_dir.txt"))
_SYNC_SKIP_DIRS = frozenset((".git", "__pycache__", "logs", "png", "design_gallery", "out", "output"))


def _sync_auth() -> bool:
    token = os.environ.get("SR_CLOUD_SYNC_TOKEN", "")
    if not token:
        return False
    given = request.headers.get("X-Sync-Token") or request.args.get("token") or ""
    return given == token


def _sync_safe_rel(rel: str) -> bool:
    """路径白名单：禁止绝对路径、目录穿越、凭据与 SQLite WAL 临时文件。"""
    if not rel or not isinstance(rel, str):
        return False
    rel = rel.lstrip("/")
    if "\\" in rel or "\0" in rel or rel.endswith(("-wal", "-shm")):
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p in _SYNC_SECRET or p in _SYNC_SKIP_DIRS for p in parts):
        return False
    return rel in _SYNC_FILES or any(rel.startswith(d) for d in _SYNC_DIRS)


def _file_md5(path: str) -> str:
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@app.route("/api/_cloud_sync/manifest", methods=["GET", "POST"])
def api_cloud_sync_manifest():
    """返回沙箱文件清单：size / mtime，可选 md5=1 附加校验值。"""
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    body = (request.get_json(silent=True) if request.method == "POST" else None) or {}
    prefix = (body.get("prefix") or request.args.get("prefix") or "").strip().lstrip("/")
    with_md5 = str(body.get("md5", request.args.get("md5", "0"))).lower() in ("1", "true", "yes")
    files = {}
    for d in _SYNC_DIRS:
        top = os.path.join(_PROJECT_ROOT, d.rstrip("/"))
        if not os.path.isdir(top):
            continue
        for dp, dns, fns in os.walk(top):
            dns[:] = [x for x in dns if x not in _SYNC_SKIP_DIRS]
            for fn in fns:
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, _PROJECT_ROOT).replace(os.sep, "/")
                if not _sync_safe_rel(rel) or (prefix and not rel.startswith(prefix)):
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rec = {"size": st.st_size, "mtime": int(st.st_mtime)}
                if with_md5:
                    try:
                        rec["md5"] = _file_md5(full)
                    except OSError:
                        pass
                files[rel] = rec
    for fn in _SYNC_FILES:
        if prefix and not fn.startswith(prefix):
            continue
        full = os.path.join(_PROJECT_ROOT, fn)
        if not os.path.isfile(full):
            continue
        st = os.stat(full)
        rec = {"size": st.st_size, "mtime": int(st.st_mtime)}
        if with_md5:
            rec["md5"] = _file_md5(full)
        files[fn] = rec
    return jsonify({
        "ok": True, "root": _PROJECT_ROOT, "prefix": prefix, "with_md5": with_md5,
        "count": len(files), "total_bytes": sum(v["size"] for v in files.values()),
        "files": files,
    })


@app.route("/api/_cloud_sync/file", methods=["GET"])
def api_cloud_sync_file():
    """查询单个文件指纹；download=1 下载文件，content=1 读取小文本文件。"""
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    rel = (request.args.get("path") or "").strip().lstrip("/")
    if not _sync_safe_rel(rel):
        return jsonify({"error": "unsafe path"}), 400
    full = os.path.join(_PROJECT_ROOT, rel)
    if not os.path.isfile(full):
        return jsonify({"error": "not found"}), 404
    if request.args.get("download") == "1":
        from flask import send_file
        return send_file(full, as_attachment=True)
    st = os.stat(full)
    out = {
        "ok": True, "path": rel, "size": st.st_size, "mtime": int(st.st_mtime),
        "mtime_str": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "md5": _file_md5(full),
    }
    if request.args.get("content") == "1" and st.st_size <= 256 * 1024:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            out["content"] = f.read()
    return jsonify(out)


@app.route("/api/_cloud_sync", methods=["POST"])
def api_cloud_sync():
    """增量补丁包：tar.gz 写入文件；特殊条目 .delete_manifest 逐行列出待删路径。"""
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    import io
    import tarfile
    raw = request.get_data(cache=False)
    if not raw:
        return jsonify({"error": "empty payload"}), 400
    written = deleted = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            for m in tf.getmembers():
                name = m.name.lstrip("/")
                if name == ".delete_manifest":
                    src = tf.extractfile(m)
                    if src is None:
                        continue
                    for line in src.read().decode("utf-8", "replace").splitlines():
                        rel = line.strip().lstrip("/")
                        if not _sync_safe_rel(rel):
                            continue
                        dest = os.path.join(_PROJECT_ROOT, rel)
                        if os.path.isfile(dest):
                            os.remove(dest)
                            deleted += 1
                    continue
                if not _sync_safe_rel(name):
                    raise ValueError("unsafe path: " + name)
                if m.isdir():
                    continue
                dest = os.path.join(_PROJECT_ROOT, name)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    continue
                with open(dest, "wb") as f:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                written += 1
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 400
    return jsonify({"ok": True, "files": written, "deleted": deleted})


@app.route("/api/_cloud_sync/chunk", methods=["POST"])
def api_cloud_sync_chunk():
    """单个大文件按偏移分块写入，避免单次 HTTP 请求超过网关体积上限。"""
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    rel = (request.headers.get("X-Sync-Path") or "").lstrip("/")
    if not _sync_safe_rel(rel):
        return jsonify({"error": "unsafe path"}), 400
    try:
        offset = int(request.headers.get("X-Sync-Offset", "0"))
    except ValueError:
        return jsonify({"error": "bad offset"}), 400
    raw = request.get_data(cache=False)
    dest = os.path.join(_PROJECT_ROOT, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if offset == 0:
        mode = "wb"
    elif os.path.isfile(dest):
        mode = "r+b"
    else:
        return jsonify({"error": "missing base chunk"}), 409
    with open(dest, mode) as f:
        f.seek(offset)
        f.write(raw)
    return jsonify({"ok": True, "path": rel, "offset": offset, "bytes": len(raw)})


@app.route("/api/_cloud_sync/dir", methods=["POST"])
def api_cloud_sync_dir():
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    if not os.path.isdir(path):
        return jsonify({"error": "not found: " + path}), 400
    set_data_dir(path)
    return jsonify({"ok": True, "path": path})


@app.route("/api/_cloud_sync/reload", methods=["POST"])
def api_cloud_sync_reload():
    """沙箱进程不可安全原地 exec 重启，仅返回提示；模板/静态文件补丁即时生效。"""
    if not _sync_auth():
        return jsonify({"error": "forbidden"}), 403
    return jsonify({
        "ok": False, "reloading": False,
        "message": "沙箱不支持进程原地重启：模板/静态文件补丁已即时生效；Python 源码变更需重新发布应用",
    })


@app.route("/api/_cloud_sync/ui", methods=["GET"])
def api_cloud_sync_ui():
    """网页版沙箱文件查询 / 校验面板（需 token）。"""
    if not _sync_auth():
        return "Forbidden", 403
    token = request.args.get("token") or request.headers.get("X-Sync-Token", "")
    html = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>沙箱文件查询</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0;padding:16px;background:#f6f7f9;color:#1f2937;font-size:13px}
.wrap{max-width:1100px;margin:auto}
h1{font-size:18px;margin:0 0 12px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;align-items:center}
input,select,button{padding:7px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;background:#fff}
button{cursor:pointer;background:#2563eb;color:#fff;border-color:#2563eb}
button.sec{background:#fff;color:#374151}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}
.stat{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:10px 14px;min-width:130px}
.stat b{display:block;font-size:16px;margin-top:2px}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #f3f4f6;white-space:nowrap}
th{background:#f9fafb;color:#6b7280;font-weight:500;position:sticky;top:0}
td.path{max-width:520px;overflow:hidden;text-overflow:ellipsis;font-family:ui-monospace,monospace;font-size:12px}
.scroll{max-height:70vh;overflow:auto;border-radius:8px}
.mono{font-family:ui-monospace,monospace;font-size:11px;color:#6b7280}
a{color:#2563eb;text-decoration:none}
#msg{color:#6b7280;font-size:12px}
</style></head><body><div class="wrap">
<h1>沙箱文件查询与校验</h1>
<div class="stats" id="stats"></div>
<div class="bar">
  <select id="prefix"><option value="">全部目录</option><option value="data/">data/</option><option value="ths_data/">ths_data/</option><option value="templates/">templates/</option><option value="static/">static/</option><option value="src/">src/</option><option value="scripts/">scripts/</option><option value=".analysis_history/">.analysis_history/</option></select>
  <input id="q" placeholder="搜索路径 / 代码，如 600519 或 index.html" style="flex:1;min-width:180px">
  <label><input type="checkbox" id="md5"> 计算 MD5</label>
  <button id="load">刷新清单</button>
  <button class="sec" id="sortMtime">按更新时间</button>
  <span id="msg"></span>
</div>
<div class="scroll"><table><thead><tr><th>路径</th><th>大小</th><th>修改时间</th><th>MD5</th><th>操作</th></tr></thead><tbody id="rows"></tbody></table></div>
</div><script>
const TOKEN="__TOKEN__";
let all=[], byMtime=false;
const H={"X-Sync-Token":TOKEN};
function fmt(n){return n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':(n/1048576).toFixed(1)+' MB'}
function ts(s){return new Date(s*1000).toLocaleString('zh-CN',{hour12:false})}
async function load(){
  const msg=document.getElementById('msg'); msg.textContent='读取清单中…';
  const p=document.getElementById('prefix').value;
  const md5=document.getElementById('md5').checked;
  const r=await fetch('/api/_cloud_sync/manifest?prefix='+encodeURIComponent(p)+'&md5='+(md5?1:0),{headers:H});
  const d=await r.json();
  if(!d.ok){msg.textContent=d.error||'读取失败';return}
  all=Object.entries(d.files).map(([k,v])=>({path:k,...v}));
  document.getElementById('stats').innerHTML=
    '<div class="stat">文件总数<b>'+d.count+'</b></div>'+
    '<div class="stat">总大小<b>'+fmt(d.total_bytes)+'</b></div>'+
    '<div class="stat">最近更新<b>'+(all.length?ts(Math.max(...all.map(x=>x.mtime))):'—')+'</b></div>'+
    '<div class="stat">数据目录<b>'+(d.root||'')+'</b></div>';
  render(); msg.textContent='共 '+all.length+' 个文件';
}
function render(){
  const q=document.getElementById('q').value.trim().toLowerCase();
  let list=all.filter(x=>!q||x.path.toLowerCase().includes(q));
  if(byMtime) list=list.sort((a,b)=>b.mtime-a.mtime); else list=list.sort((a,b)=>a.path.localeCompare(b.path));
  list=list.slice(0,600);
  document.getElementById('rows').innerHTML=list.map(x=>
    '<tr><td class="path" title="'+x.path+'">'+x.path+'</td><td>'+fmt(x.size)+'</td><td>'+ts(x.mtime)+'</td>'+
    '<td class="mono">'+(x.md5||'—')+'</td><td>'+
    '<a href="/api/_cloud_sync/file?token='+encodeURIComponent(TOKEN)+'&path='+encodeURIComponent(x.path)+'&content=1" target="_blank">详情</a> · '+
    '<a href="/api/_cloud_sync/file?token='+encodeURIComponent(TOKEN)+'&path='+encodeURIComponent(x.path)+'&download=1">下载</a></td></tr>'
  ).join('') || '<tr><td colspan="5">无匹配文件</td></tr>';
}
document.getElementById('load').onclick=load;
document.getElementById('md5').onchange=load;
document.getElementById('prefix').onchange=load;
document.getElementById('q').oninput=render;
document.getElementById('sortMtime').onclick=()=>{byMtime=!byMtime;render()};
load();
</script></body></html>"""
    return html.replace("__TOKEN__", token)


if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("  支撑/阻力位检测 Web 应用（本地数据版）")
    print("  本机访问: http://127.0.0.1:5000")
    print("  局域网访问: http://192.168.10.95:5000")
    print("=" * 60 + "\n")
    # 过滤 werkzeug 开发服务器启动时的 WARNING 提示（本地使用无需理会）
    import logging

    class _SuppressDevWarning(logging.Filter):
        def filter(self, record):
            return "development server" not in record.getMessage()

    logging.getLogger("werkzeug").addFilter(_SuppressDevWarning())
    # 由启动脚本 / launchd / 网页重启按钮拉起时禁用 reloader：
    # 单进程更稳，也不会因为改代码而在全市场扫描中途重启。
    _port = int(os.environ.get("PORT", "5000"))
    _cloud = bool(os.environ.get("PORT"))
    use_reloader = not _cloud and os.environ.get("SR_NO_RELOAD") != "1"
    # 服务启动即打开 SQLite 持久化库并迁移旧版 gzip 存档（按需查询，无需压缩解压）
    from src import trial_history
    _t0 = time.time()
    trial_history.init_db()
    print(f"[db] trial_history ready in {time.time()-_t0:.2f}s: {trial_history.db_stats()}", flush=True)
    # 全品种汇总快照：启动即就绪，首次从最近一次 all 历史迁移（无需重扫）
    scan_snapshot.init_db()
    if scan_snapshot.get_latest_id() is None:
        try:
            _entries = _read_history_index()
            _all = next((e for e in _entries if e.get("kind") == "all"), None)
            if _all:
                _old = _read_history_result(_all["id"])
                if _old and _old.get("rows"):
                    scan_snapshot.write_snapshot(_old, source="migrated")
                    print(f"[db] scan_snapshot migrated from {_all['id']}", flush=True)
        except Exception as _e:
            print(f"[db] scan_snapshot migration skipped: {_e}", flush=True)
    print(f"[db] scan_snapshot ready: {scan_snapshot.stats()}", flush=True)
    # 全盘历史已由 SQLite 永久留存，清理旧版混入单品种历史的 6MB 全盘 JSON
    _prune_legacy_all_history()
    # 服务内置每日调度器：launchd 不可用时由服务自己保证 16:00 自动汇总
    start_daily_scheduler()
    app.run(host="0.0.0.0", port=_port, debug=not _cloud, use_reloader=use_reloader)
