#!/usr/bin/env python3
"""微信服务号连接器插件：HTTP 回调验签/解密 + 客服消息发送。"""
import base64
import json
import os
import sys
import xml.etree.ElementTree as ET

import requests

sys.path.insert(0, os.environ.get("NOPASS_CORE_DIR", "/opt/nopass-agent"))
from connector_sdk import ConnectorServer, TokenCache  # noqa: E402
from wxcrypto import WXBizMsgCrypt  # noqa: E402

CHANNEL = "微信服务号"
CHANNEL_KEY = "wechat-service"
API_BASE = "https://api.weixin.qq.com/cgi-bin"
TOKEN_ERROR = {40001, 40014, 42001}
TOKENS = TokenCache()


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _qfirst(query, key):
    value = (query or {}).get(key)
    if isinstance(value, list):
        return value[0] if value else ""
    return str(value or "")


def _crypt():
    app_id = _env("WECHAT_SERVICE_APP_ID")
    token = _env("WECHAT_SERVICE_TOKEN")
    aes_key = _env("WECHAT_SERVICE_ENCODING_AES_KEY")
    if not (app_id and token and aes_key):
        raise RuntimeError("缺少微信服务号回调配置")
    return WXBizMsgCrypt(token, aes_key, app_id)


def _text_of(root, tag):
    node = root.find(tag)
    return node.text if node is not None and node.text else ""


def _message_text(root, msg_type):
    if msg_type == "text":
        return _text_of(root, "Content").strip()
    if msg_type == "link":
        title = _text_of(root, "Title")
        description = _text_of(root, "Description")
        url = _text_of(root, "Url")
        return ("用户分享了一个链接，请先读取链接内容再回答；若用户没有附带问题，"
                f"请简述要点。\n标题：{title}\n摘要：{description}\n链接：{url}")
    if msg_type == "voice":
        return _text_of(root, "Recognition") or (
            "用户发送了一条语音，但微信没有提供语音识别文本；"
            "请提示用户改用文字描述问题。")
    return ""


def verify_inbound(args):
    query = args.get("query") or {}
    method = args.get("method")
    try:
        crypt = _crypt()
    except Exception as exc:
        return {"status": 500, "body": str(exc), "events": []}
    if method == "GET":
        echo = _qfirst(query, "echostr")
        if not crypt.verify_url(
                _qfirst(query, "signature"), _qfirst(query, "timestamp"),
                _qfirst(query, "nonce"), echo):
            return {"status": 403, "body": "forbidden", "events": []}
        try:
            echo = crypt.decrypt(echo)
        except Exception:
            pass
        return {"status": 200, "body": echo, "events": []}
    if method != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    try:
        raw = base64.b64decode(args.get("body_b64") or "").decode("utf-8", "replace")
        outer = ET.fromstring(raw)
        msg_encrypt = _text_of(outer, "Encrypt")
    except Exception:
        return {"status": 400, "body": "bad xml", "events": []}
    if not msg_encrypt or not crypt.verify_signature(
            _qfirst(query, "msg_signature"), _qfirst(query, "timestamp"),
            _qfirst(query, "nonce"), msg_encrypt):
        return {"status": 403, "body": "forbidden", "events": []}
    try:
        root = ET.fromstring(crypt.decrypt(msg_encrypt))
    except Exception:
        return {"status": 400, "body": "bad encrypt", "events": []}
    msg_type = _text_of(root, "MsgType")
    openid = _text_of(root, "FromUserName")
    msg_id = _text_of(root, "MsgId")
    event = _text_of(root, "Event")
    create_time = _text_of(root, "CreateTime")
    if not openid:
        return {"status": 200, "body": "success", "events": []}
    base = {
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": _env("WECHAT_SERVICE_APP_ID"),
        "sender": openid,
        "chat_id": openid,
        "confirm_supported": False,
    }
    if msg_type == "event" and event in ("subscribe", "unsubscribe"):
        out = dict(base)
        out.update({
            "kind": event,
            "dedup_key": f"evt:{openid}:{create_time}:{event}",
        })
        return {"status": 200, "body": "success", "events": [out]}
    if msg_type == "event":
        return {"status": 200, "body": "success", "events": []}
    text = _message_text(root, msg_type)
    if not text:
        return {"status": 200, "body": "success", "events": []}
    out = dict(base)
    out.update({
        "kind": "message",
        "text": text,
        "reply_text": "",
        "dedup_key": (f"msgid:{msg_id}" if msg_id
                      else f"evt:{openid}:{create_time}:{msg_type}"),
    })
    return {"status": 200, "body": "success", "events": [out]}


def _access_token(force=False):
    app_id = _env("WECHAT_SERVICE_APP_ID")
    key = f"wechat_service_token:{app_id}"
    if force:
        TOKENS.invalidate(key)

    def fetch():
        app_secret = _env("WECHAT_SERVICE_APP_SECRET")
        if not (app_id and app_secret):
            raise RuntimeError("缺少 WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET")
        resp = requests.get(
            f"{API_BASE}/token",
            params={"grant_type": "client_credential",
                    "appid": app_id, "secret": app_secret},
            timeout=10,
        )
        data = resp.json() or {}
        token = data.get("access_token") or ""
        if not token:
            raise RuntimeError(f"获取 access_token 失败：errcode={data.get('errcode')}")
        return token, int(data.get("expires_in", 7200))

    return TOKENS.get(key, fetch)


def send(args):
    openid = str(args.get("chat_id") or "").strip()
    if not openid:
        return {"ok": False, "detail": "缺少 chat_id"}
    if args.get("kind") not in (None, "text"):
        action = args.get("action") or {}
        if action.get("type") != "text":
            return {"ok": False, "detail": "微信服务号只支持文本回复"}
        content = str(action.get("text") or "")
    else:
        content = str(args.get("text") or "")
    if not content:
        return {"ok": False, "detail": "内容为空"}
    for attempt in range(2):
        try:
            token = _access_token(force=(attempt == 1))
            resp = requests.post(
                f"{API_BASE}/message/custom/send",
                params={"access_token": token},
                json={"touser": openid, "msgtype": "text",
                      "text": {"content": content}},
                timeout=12,
            )
            data = resp.json() or {}
        except Exception as exc:
            return {"ok": False, "detail": f"微信服务号发送异常：{exc}"}
        errcode = data.get("errcode", -1)
        if errcode == 0:
            return {"ok": True, "detail": ""}
        if errcode in TOKEN_ERROR and attempt == 0:
            continue
        return {"ok": False, "detail": f"微信服务号发送失败 errcode={errcode}"}
    return {"ok": False, "detail": "微信服务号发送失败"}


server = ConnectorServer("wechat-service", "1.0.0")
server.tool(
    "verify_inbound", "校验微信服务号回调并归一化事件",
    {
        "type": "object",
        "properties": {
            "method": {"type": "string"},
            "path": {"type": "string"},
            "query": {"type": "object"},
            "headers": {"type": "object"},
            "body_b64": {"type": "string"},
        },
        "required": ["method", "path"],
    },
)(verify_inbound)
server.tool(
    "send", "发送微信服务号客服文本消息",
    {
        "type": "object",
        "properties": {
            "kind": {"type": "string"},
            "chat_id": {"type": "string"},
            "text": {"type": "string"},
            "action": {"type": "object"},
        },
        "required": ["chat_id"],
    },
)(send)

if __name__ == "__main__":
    server.run()