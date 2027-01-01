#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日汇总通知：飞书 / 钉钉 / 企业微信 / Server酱(微信) / SMTP 邮箱。

只用 Python 标准库，不引入新依赖。配置文件 notify_config.json 放在项目根目录
（已加入 .gitignore）。复制 notify_config.example.json 改名后填入自己的 webhook 即可。

命令：
    python scripts/notify.py                     # 发送一条测试消息
    python scripts/notify.py "标题" "正文"        # 自定义内容
    python scripts/notify.py --list-chats        # 列出飞书应用机器人可见的群（找 chat_id）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "notify_config.json"


def load_config(path: Path = CONFIG_FILE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _ssl_ctx() -> ssl.SSLContext:
    """优先用 certifi 的 CA 证书（python.org 安装的 Python 不带系统信任证书，
    会报 SSL: CERTIFICATE_VERIFY_FAILED）。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


try:
    from scripts.direct_http import direct_open
except ImportError:
    from direct_http import direct_open


def _open(req, timeout: int = 20):
    """直连发送，绕过失效的本地代理（Errno 61 Connection refused）。"""
    return direct_open(req, timeout=timeout, ctx=_ssl_ctx())


def _post_json(url: str, payload: dict, timeout: int = 20) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with _open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _post_form(url: str, fields: dict, timeout: int = 20) -> str:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with _open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------------- 飞书自定义机器人 ----------------
def send_feishu(cfg: dict, title: str, text: str) -> str:
    webhook = (cfg.get("webhook") or "").strip()
    if not webhook:
        raise ValueError("飞书 webhook 未配置")
    payload = {
        "msg_type": "text",
        "content": {"text": f"{title}\n{text}"},
    }
    r = _post_json(webhook, payload)
    if r.get("StatusCode", r.get("code", -1)) not in (0, None):
        raise RuntimeError(f"飞书返回错误: {r}")
    return "飞书已发送"


# ---------------- 飞书应用机器人（App ID + App Secret，走开放平台 API） ----------------
FEISHU_BASE = "https://open.feishu.cn/open-apis"


def _feishu_token(app_id: str, app_secret: str) -> str:
    """获取 tenant_access_token（应用身份）。"""
    if not (app_id and app_secret):
        raise ValueError("飞书应用配置不完整（app_id/app_secret）")
    r = _post_json(f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
                   {"app_id": app_id, "app_secret": app_secret})
    if r.get("code") != 0:
        raise RuntimeError(f"获取飞书 token 失败: code={r.get('code')} msg={r.get('msg')}")
    return r["tenant_access_token"]


def _feishu_request(method: str, path: str, token: str, payload: dict | None = None,
                    timeout: int = 20) -> dict:
    url = f"{FEISHU_BASE}{path}"
    if method == "GET":
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    else:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        })
    with _open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def list_feishu_chats(cfg: dict) -> list:
    """列出机器人所在的群，用于查找 chat_id。"""
    token = _feishu_token((cfg.get("app_id") or "").strip(), (cfg.get("app_secret") or "").strip())
    chats, page = [], ""
    for _ in range(10):                     # 最多翻 10 页，够用
        path = f"/im/v1/chats?page_size=50" + (f"&page_token={page}" if page else "")
        r = _feishu_request("GET", path, token)
        if r.get("code") != 0:
            raise RuntimeError(f"获取群列表失败: code={r.get('code')} msg={r.get('msg')}")
        chats.extend(r.get("data", {}).get("items") or [])
        page = r.get("data", {}).get("page_token") or ""
        if not page:
            break
    return chats


def send_feishu_app(cfg: dict, title: str, text: str) -> str:
    """应用机器人发文本消息。优先用配置里的 chat_id；没配则：
    机器人只在 1 个群里 → 自动发到该群；多个群 → 报错并列出 chat_id 供选择。
    """
    token = _feishu_token((cfg.get("app_id") or "").strip(), (cfg.get("app_secret") or "").strip())
    chat_id = (cfg.get("chat_id") or "").strip()
    if not chat_id:
        chats = list_feishu_chats(cfg)
        if not chats:
            raise ValueError("机器人不在任何群里：请先把机器人加入群聊，或改用 open_id 单发")
        if len(chats) == 1:
            chat_id = chats[0]["chat_id"]
        else:
            rows = "\n".join(f"  {c['chat_id']}  {c.get('name', '')}" for c in chats)
            raise ValueError(
                "机器人所在群不止一个，请在 notify_config.json 的 feishu_app.chat_id 里指定其一：\n" + rows)
    payload = {
        "receive_id": chat_id,
        "msg_type": "text",
        "content": json.dumps({"text": f"{title}\n{text}"}, ensure_ascii=False),
    }
    r = _feishu_request("POST", "/im/v1/messages?receive_id_type=chat_id", token, payload)
    if r.get("code") != 0:
        raise RuntimeError(
            f"飞书发送失败: code={r.get('code')} msg={r.get('msg')}。"
            f"常见原因：机器人不在该群里、缺少 im:message 权限、应用版本未发布")
    return "飞书应用机器人已发送"


# ---------------- 钉钉群机器人（支持加签） ----------------
def send_dingtalk(cfg: dict, title: str, text: str) -> str:
    webhook = (cfg.get("webhook") or "").strip()
    if not webhook:
        raise ValueError("钉钉 webhook 未配置")
    secret = (cfg.get("secret") or "").strip()
    if secret:
        ts = str(round(time.time() * 1000))
        sign_str = ts + "\n" + secret
        hmac_code = hmac.new(secret.encode(), sign_str.encode(), digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode())
        sep = "&" if "?" in webhook else "?"
        webhook = f"{webhook}{sep}timestamp={ts}&sign={sign}"
    r = _post_json(webhook, {"msgtype": "text", "text": {"content": f"{title}\n{text}"}})
    if r.get("errcode") not in (0, None):
        raise RuntimeError(f"钉钉返回错误: {r}")
    return "钉钉已发送"


# ---------------- 企业微信群机器人 ----------------
def send_wecom(cfg: dict, title: str, text: str) -> str:
    webhook = (cfg.get("webhook") or "").strip()
    if not webhook:
        raise ValueError("企业微信 webhook 未配置")
    r = _post_json(webhook, {"msgtype": "text", "text": {"content": f"{title}\n{text}"}})
    if r.get("errcode") not in (0, None):
        raise RuntimeError(f"企业微信返回错误: {r}")
    return "企业微信已发送"


# ---------------- Server 酱（微信推送） ----------------
def send_serverchan(cfg: dict, title: str, text: str) -> str:
    key = (cfg.get("sendkey") or "").strip()
    if not key:
        raise ValueError("Server酱 sendkey 未配置")
    url = (cfg.get("api_base") or "https://sctapi.ftqq.com").rstrip("/")
    r = _post_form(f"{url}/{key}.send", {"title": title, "desp": text.replace("\n", "\n\n")})
    if '"errno":0' not in r.replace(" ", "") and '"code":0' not in r.replace(" ", ""):
        raise RuntimeError(f"Server酱返回异常: {r[:200]}")
    return "Server酱已发送"


# ---------------- SMTP 邮箱 ----------------
def send_email(cfg: dict, title: str, text: str) -> str:
    host = (cfg.get("smtp_host") or "").strip()
    user = (cfg.get("user") or "").strip()
    password = cfg.get("password") or ""
    to = cfg.get("to") or []
    if isinstance(to, str):
        to = [x.strip() for x in to.split(",") if x.strip()]
    if not (host and user and password and to):
        raise ValueError("邮箱配置不完整（smtp_host/user/password/to）")
    port = int(cfg.get("smtp_port") or 465)
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = user
    msg["To"] = ", ".join(to)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=20) as s:
            s.login(user, password)
            s.sendmail(user, to, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, password)
            s.sendmail(user, to, msg.as_string())
    return "邮件已发送"


SENDERS = {
    "feishu": send_feishu,
    "feishu_app": send_feishu_app,
    "dingtalk": send_dingtalk,
    "wecom": send_wecom,
    "serverchan": send_serverchan,
    "email": send_email,
}


def send(title: str, text: str, config: dict | None = None, channel: str | None = None) -> str:
    """按配置发送通知；未配置时静默跳过（不影响定时任务主流程）。"""
    cfg = config if config is not None else load_config()
    ch = (channel or cfg.get("channel") or "").strip().lower()
    if not ch or ch == "none":
        return "未配置通知渠道，跳过"
    fn = SENDERS.get(ch)
    if fn is None:
        return f"未知通知渠道: {ch}"
    return fn(cfg.get(ch) or {}, title, text)


def main() -> int:
    if "--list-chats" in sys.argv:
        cfg = load_config().get("feishu_app") or {}
        try:
            chats = list_feishu_chats(cfg)
        except Exception as e:
            print(f"获取群列表失败: {e}", file=sys.stderr)
            return 1
        if not chats:
            print("机器人不在任何群里。请先在飞书群设置里把该应用机器人加入群聊。")
            return 0
        print(f"共 {len(chats)} 个群：")
        for c in chats:
            print(f"  chat_id={c['chat_id']}  名称={c.get('name','')}")
        print("\n把想接收通知的群 chat_id 填到 notify_config.json 的 feishu_app.chat_id")
        return 0
    title = sys.argv[1] if len(sys.argv) > 1 else "DENSITY·SR 通知测试"
    text = sys.argv[2] if len(sys.argv) > 2 else "如果你收到这条消息，说明通知渠道配置成功。"
    cfg = load_config()
    print("当前渠道:", cfg.get("channel") or "未配置")
    try:
        print(send(title, text, cfg))
        return 0
    except Exception as e:
        print(f"发送失败: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
