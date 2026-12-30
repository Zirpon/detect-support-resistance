#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺（TDX）公式兼容解析器与求值引擎（仅依赖 numpy / pandas）。

支持：
  - 中文变量名、:= 隐藏赋值、: 输出线、// 与 /* */ 注释
  - 算术/比较/逻辑运算（AND OR NOT）、函数调用
  - 常用行情函数 EMA SMA MA HHV LLV REF SUM CROSS IF COUNT EVERY EXIST BARSLAST 等
  - 绘图指令 DRAWICON / DRAWTEXT / STICKLINE / 颜色修饰 / 参考线
  - 精确语法报错（行号 + 列号 + 原因）

用法：
    eng = TDXEngine(source)
    if eng.errors: ...               # 语法/语义错误
    res = eng.evaluate(df)           # df 需含 date/open/high/low/close/volume
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd


class FormulaSyntaxError(Exception):
    def __init__(self, message: str, line: int, col: int):
        super().__init__(message)
        self.line, self.col = line, col


@dataclass
class Token:
    kind: str          # NUM STR IDENT OP PUNC EOF
    value: Any
    line: int
    col: int


@dataclass
class Node:
    kind: str          # num str ident unary binary call
    value: Any = None
    left: Any = None
    right: Any = None
    op: str = ""
    args: list = field(default_factory=list)
    line: int = 1
    col: int = 1


@dataclass
class EvalResult:
    outputs: dict = field(default_factory=dict)        # name -> {values, color, linethick}
    signals: list = field(default_factory=list)        # {bar,date,type,label,price,color,icon}
    reference_lines: list = field(default_factory=list)  # {value,color}
    errors: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# 词法分析
# ---------------------------------------------------------------------------
_IDENT_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.U)
_NUM_RE = re.compile(r"(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")
_COLOR_MAP = {
    "colorred": "#e53434", "colorliblue": "#60a5fa", "colorblue": "#2563eb",
    "colorgreen": "#16a34a", "colormagenta": "#c026d3", "colorgray": "#6b7280",
    "colorwhite": "#334155", "colorligray": "#94a3b8", "colordddddd": "#cbd5e1",
    "coloryellow": "#eab308", "colorcyan": "#0891b2", "colorblack": "#0f172a",
    "colororange": "#f97316", "colorpurple": "#7c3aed",
}


def tokenize(src: str) -> list[Token]:
    tokens: list[Token] = []
    i, line, col = 0, 1, 1
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\n":
            i += 1; line += 1; col = 1; continue
        if ch in " \t\r":
            i += 1; col += 1; continue
        # 注释
        if src.startswith("//", i):
            while i < n and src[i] != "\n":
                i += 1
            continue
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            if end < 0:
                raise FormulaSyntaxError("注释未闭合（缺少 */）", line, col)
            seg = src[i:end + 2]
            line += seg.count("\n")
            if "\n" in seg:
                col = len(seg) - seg.rfind("\n")
            else:
                col += len(seg)
            i = end + 2
            continue
        # 字符串
        if ch in ("'", '"'):
            q = ch; j = i + 1
            while j < n and src[j] != q:
                if src[j] == "\\":
                    j += 1
                j += 1
            if j >= n:
                raise FormulaSyntaxError("字符串未闭合", line, col)
            tokens.append(Token("STR", src[i + 1:j], line, col))
            col += j + 1 - i; i = j + 1; continue
        # 数字
        m = _NUM_RE.match(src, i)
        if m:
            raw = m.group(0)
            tokens.append(Token("NUM", float(raw), line, col))
            col += len(raw); i += len(raw); continue
        # 双字符运算符
        two = src[i:i + 2]
        if two in (":=", ">=", "<=", "!=", "<>"):
            tokens.append(Token("OP", ":=" if two == ":=" else (">=" if two == ">=" else ("<=" if two == "<=" else "!=")), line, col))
            i += 2; col += 2; continue
        # 标识符（支持中文）
        m = _IDENT_RE.match(src, i)
        if m:
            raw = m.group(0)
            tokens.append(Token("IDENT", raw, line, col))
            col += len(raw); i += len(raw); continue
        if ch in "+-*/^><=():,;":
            kind = "PUNC" if ch in "():,;" else "OP"
            tokens.append(Token(kind, ch, line, col))
            i += 1; col += 1; continue
        raise FormulaSyntaxError(f"无法识别的字符 {ch!r}", line, col)
    tokens.append(Token("EOF", None, line, col))
    return tokens


# ---------------------------------------------------------------------------
# 语法分析（递归下降）
# 优先级：OR < AND < 比较 < 加减 < 乘除 < 一元负号/NOT < ^ < 调用
# ---------------------------------------------------------------------------
class Parser:
    def __init__(self, tokens: list[Token]):
        self.t = tokens
        self.p = 0

    def cur(self) -> Token:
        return self.t[self.p]

    def eat(self, val: str | None = None) -> Token:
        tok = self.cur()
        if val is not None and tok.value != val:
            raise FormulaSyntaxError(f"期望 {val!r}，实际遇到 {tok.value!r}", tok.line, tok.col)
        self.p += 1
        return tok

    def parse(self) -> list[Node]:
        stmts = []
        while self.cur().kind != "EOF":
            if self.cur().value == ";":
                self.eat(";")
                continue
            # 赋值/输出语句：NAME := expr; 或 NAME: expr, color...;
            if (self.cur().kind == "IDENT" and self.p + 1 < len(self.t)
                    and self.t[self.p + 1].value in (":=", ":")):
                name = self.eat()
                op = self.eat()
                val = self.expr()
                stmts.append(Node("assign", value=name.value, op=op.value,
                                  left=val, line=name.line, col=name.col))
            else:
                stmts.append(self.expr())
            # 尾随样式修饰：, colormagenta / , LINETHICK2 / , COLORRED
            while self.cur().value == ",":
                self.eat(",")
                if self.cur().kind in ("IDENT", "NUM", "STR"):
                    self.eat()
                else:
                    tok = self.cur()
                    raise FormulaSyntaxError(f"样式修饰不完整，遇到 {tok.value!r}", tok.line, tok.col)
            if self.cur().kind != "EOF" and self.cur().value != ";":
                tok = self.cur()
                raise FormulaSyntaxError(f"语句结束后期望 ';'，实际遇到 {tok.value!r}", tok.line, tok.col)
            if self.cur().value == ";":
                self.eat(";")
        return stmts

    def expr(self) -> Node:
        return self.or_expr()

    def or_expr(self) -> Node:
        node = self.and_expr()
        while isinstance(self.cur().value, str) and self.cur().value.upper() == "OR":
            tok = self.eat()
            node = Node("binary", op="OR", left=node, right=self.and_expr(), line=tok.line, col=tok.col)
        return node

    def and_expr(self) -> Node:
        node = self.cmp_expr()
        while isinstance(self.cur().value, str) and self.cur().value.upper() == "AND":
            tok = self.eat()
            node = Node("binary", op="AND", left=node, right=self.cmp_expr(), line=tok.line, col=tok.col)
        return node

    def cmp_expr(self) -> Node:
        node = self.add_expr()
        while self.cur().kind == "OP" and self.cur().value in (">", "<", ">=", "<=", "=", "!="):
            tok = self.eat()
            node = Node("binary", op=tok.value, left=node, right=self.add_expr(), line=tok.line, col=tok.col)
        return node

    def add_expr(self) -> Node:
        node = self.mul_expr()
        while self.cur().kind == "OP" and self.cur().value in ("+", "-"):
            tok = self.eat()
            node = Node("binary", op=tok.value, left=node, right=self.mul_expr(), line=tok.line, col=tok.col)
        return node

    def mul_expr(self) -> Node:
        node = self.unary()
        while self.cur().kind == "OP" and self.cur().value in ("*", "/"):
            tok = self.eat()
            node = Node("binary", op=tok.value, left=node, right=self.unary(), line=tok.line, col=tok.col)
        return node

    def unary(self) -> Node:
        tok = self.cur()
        if tok.kind == "OP" and tok.value in ("-", "+"):
            self.eat()
            return Node("unary", op=tok.value, left=self.unary(), line=tok.line, col=tok.col)
        if tok.kind == "IDENT" and tok.value.upper() == "NOT":
            self.eat()
            return Node("unary", op="NOT", left=self.unary(), line=tok.line, col=tok.col)
        return self.power()

    def power(self) -> Node:
        node = self.atom()
        if self.cur().kind == "OP" and self.cur().value == "^":
            tok = self.eat()
            node = Node("binary", op="^", left=node, right=self.unary(), line=tok.line, col=tok.col)
        return node

    def atom(self) -> Node:
        tok = self.cur()
        if tok.kind == "NUM":
            self.eat()
            return Node("num", value=tok.value, line=tok.line, col=tok.col)
        if tok.kind == "STR":
            self.eat()
            return Node("str", value=tok.value, line=tok.line, col=tok.col)
        if tok.value == "(":
            self.eat("(")
            node = self.expr()
            self.eat(")")
            return node
        if tok.kind == "IDENT":
            self.eat()
            if self.cur().value == "(":
                self.eat("(")
                args = []
                if self.cur().value != ")":
                    args.append(self.expr())
                    while self.cur().value == ",":
                        self.eat(",")
                        args.append(self.expr())
                self.eat(")")
                return Node("call", value=tok.value.upper(), args=args, line=tok.line, col=tok.col)
            return Node("ident", value=tok.value, line=tok.line, col=tok.col)
        raise FormulaSyntaxError(f"表达式不完整，遇到 {tok.value!r}", tok.line, tok.col)


# ---------------------------------------------------------------------------
# 内置函数
# ---------------------------------------------------------------------------
def _scalar(x) -> float:
    """参数可能是标量或常量序列（如 SHORT := 5），统一取标量。"""
    a = np.asarray(x, dtype=float)
    return float(a.flat[-1]) if a.size else 0.0


def _as_arr(x, n: int) -> np.ndarray:
    a = np.asarray(x, dtype=float)
    if a.ndim == 0:
        return np.full(n, float(a))
    if len(a) != n:
        raise ValueError(f"序列长度不一致: {len(a)} != {n}")
    return a


def _ma(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(x).rolling(n, min_periods=1).mean().to_numpy()


def _ema(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def _sma(x, n, m):
    """同花顺 SMA(X,N,M)：Y = (M*X + (N-M)*Y') / N"""
    n, m = max(1, int(_scalar(n))), max(1, int(_scalar(m)))
    a = np.asarray(x, dtype=float)
    y = np.empty_like(a)
    y[0] = a[0]
    for i in range(1, len(a)):
        y[i] = (m * a[i] + (n - m) * y[i - 1]) / n
    return y


def _hhv(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(x).rolling(n, min_periods=1).max().to_numpy()


def _llv(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(x).rolling(n, min_periods=1).min().to_numpy()


def _ref(x, n):
    n = max(0, int(_scalar(n)))
    a = np.asarray(x, dtype=float)
    out = np.full_like(a, np.nan)
    if n < len(a):
        out[n:] = a[:len(a) - n]
    return out


def _sum(x, n):
    n = max(0, int(_scalar(n)))
    if n == 0:                       # 同花顺 SUM(X,0) = 从首根累计
        return np.nancumsum(np.asarray(x, dtype=float))
    return pd.Series(x).rolling(n, min_periods=1).sum().to_numpy()


def _cross(a, b):
    """CROSS(A,B)：A 上穿 B（前一根 A<=B，当前 A>B）"""
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    out = np.zeros(len(a), dtype=float)
    if len(a) > 1:
        out[1:] = ((a[1:] > b[1:]) & (a[:-1] <= b[:-1])).astype(float)
    return out


def _count(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(np.nan_to_num(x)).rolling(n, min_periods=1).sum().to_numpy()


def _every(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(np.nan_to_num(x)).rolling(n, min_periods=1).min().to_numpy()


def _exist(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(np.nan_to_num(x)).rolling(n, min_periods=1).max().to_numpy()


def _barslast(x):
    a = np.nan_to_num(np.asarray(x, dtype=float)).astype(bool)
    out = np.full(len(a), np.nan)
    last = -1
    for i, v in enumerate(a):
        out[i] = i - last - 1 if last >= 0 else np.nan
        if v:
            last = i
    return out


def _std(x, n):
    n = max(1, int(_scalar(n)))
    return pd.Series(x).rolling(n, min_periods=1).std(ddof=0).fillna(0).to_numpy()


def _if(c, a, b):
    return np.where(np.nan_to_num(c) != 0, a, b)


def _between(a, b, c):
    return ((a >= b) & (a <= c)).astype(float)


FUNCS = {
    "EMA": (2, lambda a, n: _ema(a, n)),
    "SMA": (3, _sma),
    "MA": (2, _ma),
    "HHV": (2, _hhv),
    "LLV": (2, _llv),
    "REF": (2, _ref),
    "SUM": (2, _sum),
    "CROSS": (2, _cross),
    "IF": (3, _if),
    "MAX": (2, lambda a, b: np.fmax(a, b)),
    "MIN": (2, lambda a, b: np.fmin(a, b)),
    "ABS": (1, lambda a: np.abs(a)),
    "SQRT": (1, lambda a: np.sqrt(np.maximum(a, 0))),
    "LN": (1, lambda a: np.log(np.maximum(a, 1e-12))),
    "LOG": (1, lambda a: np.log10(np.maximum(a, 1e-12))),
    "POW": (2, lambda a, b: np.power(a, b)),
    "COUNT": (2, _count),
    "EVERY": (2, _every),
    "EXIST": (2, _exist),
    "BARSLAST": (1, _barslast),
    "STD": (2, _std),
    "AVEDEV": (2, lambda x, n: pd.Series(x).rolling(max(1, int(_scalar(n))), min_periods=1).apply(
        lambda s: np.mean(np.abs(s - np.mean(s))), raw=True).to_numpy()),
    "BETWEEN": (3, _between),
    "INTPART": (1, lambda a: np.trunc(a)),
    "ROUND2": (1, lambda a: np.round(a, 2)),
    "CONST": (1, lambda a: np.full(len(a), a[-1] if len(a) else np.nan)),
    # 绘图函数（求值返回条件/位置序列，由语句层处理成信号）
    "DRAWICON": (3, lambda c, p, icon: c),
    "DRAWTEXT": (3, lambda c, p, txt: c),
    "STICKLINE": (5, lambda c, p1, p2, w, empty: c),
    "DRAWBAND": (3, lambda a, b, c: a),
    "NODRAW": (0, lambda: 0),
}

BUILTIN_SERIES = {
    "CLOSE": "close", "C": "close", "OPEN": "open", "O": "open",
    "HIGH": "high", "H": "high", "LOW": "low", "L": "low",
    "VOL": "volume", "V": "volume", "VOLUME": "volume",
    "AMOUNT": "amount", "AMO": "amount",
}


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------
class TDXEngine:
    def __init__(self, source: str):
        self.source = source
        self.stmts: list[Node] = []
        self.errors: list[dict] = []
        try:
            self.stmts = Parser(tokenize(source)).parse()
        except FormulaSyntaxError as e:
            self.errors.append({"line": e.line, "col": e.col, "message": str(e)})

    def validate(self) -> list[dict]:
        """静态校验：语法 + 函数名/参数个数 + 未定义变量。"""
        if self.errors:
            return self.errors
        defined = {k.lower() for k in BUILTIN_SERIES}
        for st in self.stmts:
            self._check_stmt(st, defined)
        return self.errors

    def _check_stmt(self, node: Node, defined: set[str]):
        if node.kind == "assign":
            self._check_stmt(node.left, defined)
            defined.add(node.value.lower())
            return
        if node.kind == "ident":
            key = node.value.lower()
            if key not in defined and key not in _COLOR_MAP and key not in ("drawnow", "nodraw"):
                self.errors.append({"line": node.line, "col": node.col,
                                    "message": f"未定义变量 {node.value!r}"})
        elif node.kind == "call":
            fn = node.value.upper()
            if fn not in FUNCS:
                self.errors.append({"line": node.line, "col": node.col,
                                    "message": f"不支持的函数 {node.value}()"})
            else:
                need, _ = FUNCS[fn]
                if len(node.args) != need:
                    self.errors.append({"line": node.line, "col": node.col,
                                        "message": f"{fn}() 需要 {need} 个参数，实际 {len(node.args)} 个"})
            for a in node.args:
                self._check_stmt(a, defined)
        elif node.kind in ("binary", "unary"):
            self._check_stmt(node.left, defined)
            self._check_stmt(node.right, defined)

    def evaluate(self, df: pd.DataFrame) -> EvalResult:
        res = EvalResult()
        if self.errors:
            res.errors = list(self.errors)
            return res
        n = len(df)
        env: dict[str, np.ndarray] = {
            key.lower(): df[col].to_numpy(dtype=float) if col in df.columns else np.zeros(n)
            for key, col in BUILTIN_SERIES.items()
        }
        env["currbarscount"] = np.arange(n, 0, -1, dtype=float)
        env["barscount"] = np.full(n, n, dtype=float)
        dates = df["date"].astype(str).tolist() if "date" in df.columns else [str(i) for i in range(n)]

        for st in self.stmts:
            try:
                self._exec_stmt(st, env, dates, res)
            except Exception as e:
                res.errors.append({"line": st.line, "col": st.col, "message": str(e)})
                if len(res.errors) >= 10:
                    break
        return res

    def _exec_stmt(self, st: Node, env: dict, dates: list, res: EvalResult):
        n = len(dates)
        if st.kind == "assign":
            val = self._eval(st.left, env, n)
            env[st.value.lower()] = val
            if st.op == ":":
                res.outputs[st.value] = {
                    "values": val,
                    "color": self._line_color(st.line, "#2563eb"),
                }
            return
        # 绘图函数直接作为语句
        if st.kind == "call" and st.value in ("DRAWICON", "DRAWTEXT", "STICKLINE"):
            vals = [self._eval(a, env, n) for a in st.args]
            cond = np.nan_to_num(vals[0]) != 0
            color = "#2563eb"
            # 检查语句尾随颜色（AST 中通常为逗号表达式的 binary，简单从源码行解析）
            color = self._line_color(st.line, color)
            for i in np.flatnonzero(cond):
                item = {"bar": int(i), "date": dates[i], "type": st.value.lower(),
                        "price": float(vals[1][i]) if i < len(vals[1]) else 0.0,
                        "color": color}
                if st.value == "DRAWICON":
                    item["icon"] = int(vals[2][i]) if i < len(vals[2]) else 1
                    item["label"] = {1: "共振买", 2: "共振卖", 3: "底背离", 4: "顶背离"}.get(item["icon"], "信号")
                elif st.value == "DRAWTEXT":
                    item["text"] = str(st.args[2].value) if st.args[2].kind == "str" else ""
                    item["label"] = item["text"]
                    item["price"] = float(vals[1][i])
                else:
                    item["p1"] = float(vals[1][i]); item["p2"] = float(vals[2][i])
                    item["label"] = "强势" if color not in ("#16a34a",) else "弱势"
                res.signals.append(item)
            return
        # 颜色/常数参考线：0, colorwhite;
        if st.kind == "num":
            res.reference_lines.append({"value": st.value, "color": self._line_color(st.line, "#94a3b8")})
            return
        self._eval(st, env, n)

    def _line_color(self, line: int, default: str) -> str:
        lines = self.source.splitlines()
        if 1 <= line <= len(lines):
            text = lines[line - 1]
            for name, hexv in _COLOR_MAP.items():
                if re.search(rf"(?i)\b{name}\b", text):
                    return hexv
        return default

    def _eval(self, node: Node, env: dict, n: int):
        if node.kind == "num":
            return np.full(n, float(node.value))
        if node.kind == "str":
            return np.full(n, np.nan)
        if node.kind == "ident":
            key = node.value.lower()
            if key in env:
                return env[key]
            if key in _COLOR_MAP:
                return np.full(n, np.nan)
            raise ValueError(f"未定义变量 {node.value!r}")
        if node.kind == "unary":
            v = self._eval(node.left, env, n)
            if node.op == "-":
                return -v
            if node.op == "+":
                return v
            if node.op == "NOT":
                return (np.nan_to_num(v) == 0).astype(float)
        if node.kind == "binary":
            a = self._eval(node.left, env, n)
            b = self._eval(node.right, env, n)
            op = node.op
            with np.errstate(all="ignore"):
                if op == "+": return a + b
                if op == "-": return a - b
                if op == "*": return a * b
                if op == "/": return np.where(b == 0, np.nan, a / b)
                if op == "^": return np.power(a, b)
                if op == ">": return (a > b).astype(float)
                if op == "<": return (a < b).astype(float)
                if op == ">=": return (a >= b).astype(float)
                if op == "<=": return (a <= b).astype(float)
                if op in ("=", "=="): return (a == b).astype(float)
                if op in ("!=", "<>"): return (a != b).astype(float)
                if op == "AND": return ((np.nan_to_num(a) != 0) & (np.nan_to_num(b) != 0)).astype(float)
                if op == "OR": return ((np.nan_to_num(a) != 0) | (np.nan_to_num(b) != 0)).astype(float)
            raise ValueError(f"不支持的运算符 {op}")
        if node.kind == "call":
            fn = node.value.upper()
            if fn not in FUNCS:
                raise ValueError(f"不支持的函数 {node.value}()")
            need, impl = FUNCS[fn]
            if len(node.args) != need:
                raise ValueError(f"{fn}() 需要 {need} 个参数，实际 {len(node.args)} 个")
            args = [self._eval(a, env, n) for a in node.args]
            return _as_arr(impl(*args), n)
        raise ValueError(f"未知节点 {node.kind}")
