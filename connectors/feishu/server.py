#!/usr/bin/env python3
"""飞书连接器插件：只做飞书协议，不碰 profile、模型与会话编排。"""
import base64
import json
import os
import sys

import requests

sys.path.insert(0, os.environ.get("NOPASS_CORE_DIR", "/opt/nopass-agent"))
from connector_sdk import ConnectorServer, TokenCache  # noqa: E402
from protocol import (  # noqa: E402
    build_confirm_card,
    card_action,
    decrypt_event,
    decrypt_url_verification,
    message_text,
    quoted_message_id,
    verify_signature,
    verify_token,
)

CHANNEL = "飞书"
CHANNEL_KEY = "feishu"
BASE = "https://open.feishu.cn/open-apis"
TOKEN_ERROR_CODES = {99991661, 99991663, 99991664, 99991668, 99991677}
TOKENS = TokenCache()


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _tenant_token(force=False):
    key = "tenant_access_token"
    if force:
        TOKENS.invalidate(key)

    def fetch():
        app_id = _env("FEISHU_APP_ID")
        app_secret = _env("FEISHU_APP_SECRET")
        if not (app_id and app_secret):
            raise RuntimeError("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
        resp = requests.post(
            f"{BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
        )
        data = resp.json() or {}
        if not data.get("tenant_access_token"):
            raise RuntimeError(
                f"取 tenant_access_token 失败：HTTP {resp.status_code} {str(data)[:200]}")
        return data["tenant_access_token"], int(data.get("expire", 7200))

    return TOKENS.get(key, fetch)


def _api(method, path, params=None, payload=None):
    """带一次令牌刷新重试的飞书 OpenAPI 调用。"""
    for attempt in range(2):
        token = _tenant_token(force=(attempt == 1))
        resp = requests.request(
            method, f"{BASE}{path}",
            params=dict(params or {}),
            headers={"Authorization": f"Bearer {token}"},
            json=payload, timeout=12,
        )
        data = resp.json() or {}
        if data.get("code") == 0:
            return True, data
        if data.get("code") in TOKEN_ERROR_CODES and attempt == 0:
            continue
        return False, data
    return False, {}


def _message_text_from_content(msg_type, content_raw):
    try:
        c = json.loads(content_raw or "{}")
    except Exception:
        return ""
    if msg_type == "text":
        return (c.get("text") or "").strip()
    if msg_type == "post":
        parts = []
        for para in c.get("content") or []:
            for node in para or []:
                if isinstance(node, dict) and node.get("tag") in ("text", "a"):
                    t = (node.get("text") or "").strip()
                    if t:
                        parts.append(t)
        return "\n".join(parts).strip()
    return ""


def _fetch_message_text(message_id):
    if not message_id:
        return ""
    try:
        ok, data = _api("GET", f"/im/v1/messages/{message_id}")
        if not ok:
            return ""
        items = ((data.get("data") or {}).get("items") or [])
        if not items:
            return ""
        item = items[0] or {}
        return _message_text_from_content(
            item.get("msg_type") or "", item.get("content") or "")
    except Exception:
        return ""


def _qfirst(query, key):
    value = (query or {}).get(key)
    if isinstance(value, list):
        return value[0] if value else ""
    return str(value or "")


def verify_inbound(args):
    if args.get("method") != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    try:
        raw = base64.b64decode(args.get("body_b64") or "")
        outer = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"status": 400, "body": "bad json", "events": []}
    if not isinstance(outer, dict):
        return {"status": 400, "body": "bad json", "events": []}

    encrypt_key = _env("FEISHU_ENCRYPT_KEY")
    verification_token = _env("FEISHU_VERIFICATION_TOKEN")
    headers = args.get("headers") or {}

    verify_payload = decrypt_url_verification(encrypt_key, outer)
    if verify_payload is not None:
        if not verify_token(verify_payload, verification_token):
            return {"status": 403, "body": "forbidden", "events": []}
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(
                {"challenge": verify_payload.get("challenge", "")},
                ensure_ascii=False),
            "events": [],
        }

    timestamp = headers.get("x-lark-request-timestamp", "")
    nonce = headers.get("x-lark-request-nonce", "")
    signature = headers.get("x-lark-signature", "")
    if not verify_signature(timestamp, nonce, signature, encrypt_key, raw):
        return {"status": 403, "body": "forbidden", "events": []}
    if "encrypt" in outer:
        if not encrypt_key:
            return {"status": 403, "body": "forbidden", "events": []}
        try:
            payload = json.loads(decrypt_event(encrypt_key, outer.get("encrypt", "")))
        except Exception:
            return {"status": 400, "body": "bad encrypt", "events": []}
    else:
        payload = outer
    if not isinstance(payload, dict):
        return {"status": 400, "body": "bad payload", "events": []}
    if not verify_token(payload, verification_token):
        return {"status": 403, "body": "forbidden", "events": []}

    header = payload.get("header") or {}
    event_type = header.get("event_type") or ""
    if event_type == "im.message.receive_v1":
        event = payload.get("event") or {}
        message = event.get("message") or {}
        sender = event.get("sender") or {}
        sender_id = sender.get("sender_id") or {}
        sender_open_id = sender_id.get("open_id") or ""
        sender_type = sender.get("sender_type") or ""
        chat_id = message.get("chat_id") or ""
        text = message_text(message)
        if (sender_type and sender_type != "user") or not (sender_open_id and chat_id and text):
            return {"status": 200, "body": json.dumps({"code": 0}), "events": []}
        quoted = _fetch_message_text(quoted_message_id(message))
        if quoted:
            text = f"[Replying to: {quoted}]\n{text}"
        out = {
            "kind": "message",
            "channel": CHANNEL,
            "channel_key": CHANNEL_KEY,
            "bot_id": _env("FEISHU_APP_ID"),
            "sender": sender_open_id,
            "chat_id": chat_id,
            "text": text,
            "reply_text": "",
            "dedup_key": message.get("message_id") or "",
            "confirm_supported": True,
        }
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps({"code": 0}),
            "events": [out],
        }
    if event_type == "card.action.trigger":
        event = card_action(payload)
        if event:
            event.update({"channel": CHANNEL, "channel_key": CHANNEL_KEY,
                          "bot_id": _env("FEISHU_APP_ID")})
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps({"toast": {"type": "info", "content": "已收到"}},
                               ensure_ascii=False),
            "events": [event] if event else [],
        }
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps({"code": 0}),
        "events": [],
    }


def _send_feishu(chat_id, msg_type, content):
    ok, data = _api(
        "POST", "/im/v1/messages", params={"receive_id_type": "chat_id"},
        payload={"receive_id": chat_id, "msg_type": msg_type, "content": content},
    )
    if ok:
        return {"ok": True, "detail": ""}
    return {"ok": False, "detail": f"飞书发送失败：{str(data)[:200]}"}


def send(args):
    chat_id = str(args.get("chat_id") or "")
    if not chat_id:
        return {"ok": False, "detail": "缺少 chat_id"}
    kind = args.get("kind") or "text"
    if kind == "text":
        action = {"type": "text", "text": str(args.get("text") or "")}
    else:
        action = args.get("action") or {}
    action_type = action.get("type")
    try:
        if action_type == "text":
            text = str(action.get("text") or "")
            if not text:
                return {"ok": False, "detail": "内容为空"}
            content = json.dumps({"text": text}, ensure_ascii=False)
            return _send_feishu(chat_id, "text", content)
        if action_type == "confirm":
            return _send_feishu(chat_id, "interactive", build_confirm_card(action))
        return {"ok": False, "detail": f"飞书不支持的动作用：{action_type}"}
    except Exception as exc:
        return {"ok": False, "detail": f"飞书发送异常：{exc}"}


server = ConnectorServer("feishu", "1.0.0")
server.tool(
    "verify_inbound", "校验飞书回调签名并归一化事件",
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
    "send", "发送飞书文本或确认卡片",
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