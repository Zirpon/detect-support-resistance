"""界面偏好持久化：按「背景 / 布局 / 配色 / K线密度 / 十字线」独立维度自由组合。

用户在主页「外观设置」或设计对比页点「应用」后立即写入 data/ui_prefs.json，
页面读取即生效，不再把整套方案打包混在一起。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PREFS_FILE = ROOT / "data" / "ui_prefs.json"

_lock = threading.RLock()

# 各维度独立可选，任意组合互不覆盖
DIMENSIONS: dict[str, list[dict[str, Any]]] = {
    "bg": [
        {"id": "paper", "name": "亮白纸面", "desc": "纯白底 + 浅灰卡片，清晰研报风", "swatch": "#ffffff"},
        {"id": "mist", "name": "浅灰研报", "desc": "柔和浅灰底 + 纯白卡片", "swatch": "#f1f5f9"},
        {"id": "ink", "name": "墨白暖纸", "desc": "米白暖底 + 深墨字", "swatch": "#faf7f0"},
        {"id": "night", "name": "暗夜终端", "desc": "深蓝黑底 + 青蓝强调", "swatch": "#05090f"},
        {"id": "aurora", "name": "极光深蓝", "desc": "深色动态光晕背景", "swatch": "#07111a"},
    ],
    "home_layout": [
        {"id": "L-narrow", "name": "窄侧栏 · 上下堆叠", "desc": "方案 11：200px 侧栏 + 单列内容"},
        {"id": "L-classic", "name": "经典单列", "desc": "顶部导航 + 单列通栏"},
        {"id": "L-matrix", "name": "双列矩阵", "desc": "左宽右窄，右侧吸顶"},
        {"id": "L-split", "name": "对等双栏", "desc": "左右各半"},
        {"id": "L-3col", "name": "三栏工作台", "desc": "左侧吸顶 + 主区 + 右侧"},
    ],
    "accent": [
        {"id": "blue", "name": "经典蓝", "desc": "沉稳交易蓝", "swatch": "#2563eb"},
        {"id": "gold", "name": "研报金", "desc": "暖金强调", "swatch": "#b8843a"},
        {"id": "teal", "name": "青绿", "desc": "清爽青绿", "swatch": "#0d9488"},
        {"id": "violet", "name": "紫罗兰", "desc": "柔和紫调", "swatch": "#7c3aed"},
        {"id": "cyan", "name": "科技青", "desc": "终端青蓝", "swatch": "#38d7ff"},
    ],
    "kline_density": [
        {"id": "60", "name": "极稀疏 · 60 根", "desc": "适合长线定位"},
        {"id": "120", "name": "稀疏 · 120 根", "desc": "K 线间距宽"},
        {"id": "180", "name": "标准 · 180 根", "desc": "约 9 个月日线"},
        {"id": "250", "name": "密集 · 250 根", "desc": "约 1 年日线"},
        {"id": "auto", "name": "自适应宽度", "desc": "按图表宽度保持单根宽度恒定"},
    ],
    "kline_cross": [
        {"id": "hair", "name": "极细 · 无高亮带", "desc": "线宽 0.5px，不遮挡 K 线", "thickness": 0.5, "hl": False},
        {"id": "fine", "name": "细线 · 高亮带", "desc": "线宽 0.8px + 当前 K 线高亮", "thickness": 0.8, "hl": True},
        {"id": "normal", "name": "标准 · 高亮带", "desc": "线宽 1.3px + 高亮带", "thickness": 1.3, "hl": True},
        {"id": "bold", "name": "加粗 · 强定位", "desc": "线宽 2.2px + 高亮带", "thickness": 2.2, "hl": True},
    ],
}

DEFAULTS: dict[str, Any] = {
    "bg": "paper",              # 背景：paper|mist|ink|night|aurora
    "home_layout": "L-narrow",  # 主页布局
    "home_plan": 11,            # 兼容旧字段
    "home_theme": "light",      # 兼容旧字段（随 bg 联动）
    "accent": "blue",           # 强调配色：blue|gold|teal|violet|cyan
    "kline_density": "180",     # K 线显示根数
    "kline_cross": "fine",      # 十字线粗细与高亮带
    "kline_style": "k15",       # 兼容旧字段
    "kline_plan": 15,
    "kline_theme": "light",
}

_VALID = {k: {o["id"] for o in opts} for k, opts in DIMENSIONS.items()}


def _read_json(path: Path, default: Any):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def get_prefs() -> dict:
    """返回当前偏好（缺失项用默认值补齐）。"""
    with _lock:
        data = _read_json(PREFS_FILE, {})
        if not isinstance(data, dict):
            data = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in data.items() if v is not None})
    return out


def update_prefs(patch: dict) -> dict:
    """合并更新偏好；只接受合法维度值，背景变化时联动旧 theme 字段。"""
    if not isinstance(patch, dict):
        return get_prefs()
    with _lock:
        cur = get_prefs()
        for k, v in patch.items():
            if k in _VALID:
                if str(v) in _VALID[k]:
                    cur[k] = str(v)
            elif k in DEFAULTS and v is not None:
                cur[k] = v
        # 兼容旧字段：home_theme / kline_theme 随 bg 联动，便于旧页面读取
        if "bg" in patch and str(patch["bg"]) in _VALID["bg"]:
            cur["home_theme"] = "dark" if cur["bg"] in ("night", "aurora") else "light"
            cur["kline_theme"] = cur["home_theme"]
        _write_json(PREFS_FILE, cur)
        return cur


def reset_prefs() -> dict:
    with _lock:
        _write_json(PREFS_FILE, dict(DEFAULTS))
        return dict(DEFAULTS)


def dimension_options() -> dict:
    return DIMENSIONS
