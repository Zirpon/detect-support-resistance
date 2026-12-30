# -*- coding: utf-8 -*-
"""
策略层公共数据结构。

Strategy 是"在给定 K 线上给出可执行决策"的统一接口，
与支撑/阻力检测（SR）互补：SR 回答"价格会在哪里停下"，
Strategy 回答"在该位置该不该出手、止损放哪、买多少、何时走"。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Condition:
    """一条入场条件的判定结果（可解释性核心）"""
    name: str
    ok: bool | None          # True/False/None(数据不足无法判定)
    detail: str = ""
    required: bool = True    # 是否为硬条件（决定是否给出买点）


@dataclass
class Entry:
    """一个买点的完整交易计划"""
    method: str              # pullback / breakout / ep_gap
    method_label: str
    signal: str              # ready / watch / wait / skip
    signal_label: str
    entry_price: float | None
    stop_price: float | None
    stop_pct: float | None   # 入场到止损的距离(%)
    stop_basis: str          # 止损放哪的依据
    r_multiple: float | None # 潜在目标位（R）
    target_price: float | None
    position_pct: float | None  # 建议仓位(占账户%)
    risk_per_trade: float    # 单笔风险(账户%)
    conditions: list[Condition] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


@dataclass
class StrategyResult:
    symbol: str
    name: str
    tf: str
    price: float
    date: str
    regime: dict             # 大盘/市场环境过滤
    entries: list[Entry]
    exit_plan: dict
    screening: dict          # 选股扫描器结果
    indicators: dict         # EMA/AVWAP/ADR 等数值
    caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "tf": self.tf,
            "price": self.price,
            "date": self.date,
            "regime": self.regime,
            "entries": [e.to_dict() for e in self.entries],
            "exit_plan": self.exit_plan,
            "screening": self.screening,
            "indicators": self.indicators,
            "caveats": self.caveats,
        }


class Strategy:
    """策略基类：子类实现 analyze(df, symbol, tf, **params) -> StrategyResult"""
    key = "base"
    title = "基础策略"
    description = ""

    def analyze(self, df, symbol: str, tf: str, **params) -> StrategyResult:
        raise NotImplementedError
