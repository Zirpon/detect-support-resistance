# -*- coding: utf-8 -*-
"""
交易策略层

与支撑/阻力检测互补：
    SR       —— 价格会在哪里停下（关键位 + 概率）
    Strategy —— 在该位置该不该出手、止损放哪、买多少、何时离场

当前实现：
    martin  —— Martin 窄止损高 R 策略（回调 / 突破 / 财报跳空）
"""
from .base import Strategy, StrategyResult, Entry, Condition
from .martin import MartinStrategy

STRATEGIES = {
    "martin": MartinStrategy,
}


def get_strategy(key: str) -> Strategy:
    cls = STRATEGIES.get(key)
    if not cls:
        raise KeyError(f"未知策略: {key}")
    return cls()
