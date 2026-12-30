#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直连 HTTP 工具：绕过继承的本地代理环境变量。

背景：Flask 服务可能从带 HTTP(S)_PROXY 环境变量的终端启动（如某些 IDE /
AI 会话注入的 127.0.0.1 本地代理）。当该代理端口随会话关闭而失效时，
urllib 请求会报 `Errno 61 Connection refused`。HiThink API 等数据源
直连即可访问，无需代理，因此这里统一使用无代理 opener。

用法：
    from direct_http import direct_open
    with direct_open(req, timeout=60, ctx=ssl_ctx) as resp: ...
"""
from __future__ import annotations


def direct_open(req, timeout: int, ctx=None):
    """以无代理方式打开请求，返回可作为上下文管理器的响应对象。"""
    import urllib.request
    handlers = [urllib.request.ProxyHandler({})]
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)
