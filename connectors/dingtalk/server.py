#!/usr/bin/env python3
"""钉钉连接器插件：HTTP 回调模式，不带任何 Stream 长连接。"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.environ.get("NOPASS_CORE_DIR", "/opt/nopass-agent"))
from connector_sdk import ConnectorServer, TokenCache  # noqa: E402

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"
API_BASE = "https://api.dingtalk.com"
TOKENS = TokenCache()


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _qfirst(query, key):
    value = (query or {}).get(key)
    if isinstance(value, list):
        return value[0] if value else ""
    return str(value or "")


def _verify_sign(headers):
    timestamp = str(headers.get("timestamp") or "")
    sign = str(headers.get("sign") or "")
    secret = _env("DINGTALK_CLIENT_SECRET")
    if not (timestamp and sign and secret):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() * 1000 - ts) > 60 * 60 * 1000:
        return False
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}\n{secret}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode("ascii"), sign)


def _sender(incoming):
    corp_id = str(incoming.get("senderCorpId") or "").strip()
    staff_id = str(incoming.get("senderStaffId") or "").strip()
    if not (corp_id and staff_id):
        return "", ""
    return f"{corp_id}:{staff_id}", staff_id


def verify_inbound(args):
    if args.get("method") != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    headers = args.get("headers") or {}
    if not _verify_sign(headers):
        return {"status": 403, "body": "forbidden", "events": []}
    try:
        raw = base64.b64decode(args.get("body_b64") or "")
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"status": 400, "body": "bad json", "events": []}
    if not isinstance(data, dict):
        return {"status": 400, "body": "bad json", "events": []}
    if "encrypt" in data:
        return {"status": 400, "body": "encrypted callback not supported", "events": []}
    msg_type = str(data.get("msgtype") or data.get("msgType") or "")
    if msg_type != "text":
        return {"status": 200, "body": json.dumps({"success": True}), "events": []}
    text_obj = data.get("text") or {}
    text = str(text_obj.get("content") or "").strip()
    if not text:
        return {"status": 200, "body": json.dumps({"success": True}), "events": []}
    sender, staff_id = _sender(data)
    if not sender:
        return {"status": 200, "body": json.dumps({"success": True}), "events": []}
    conversation_id = str(data.get("conversationId") or "").strip()
    conversation_type = str(data.get("conversationType") or "").strip()
    chat_id = staff_id if conversation_type in ("1", "single") else (conversation_id or staff_id)
    event = {
        "kind": "message",
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": _env("DINGTALK_CLIENT_ID"),
        "sender": sender,
        "chat_id": chat_id,
        "text": text,
        "reply_text": "",
        "dedup_key": str(data.get("msgId") or ""),
        "confirm_supported": False,
    }
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps({"success": True}),
        "events": [event],
    }


def _access_token(force=False):
    key = "dingtalk_access_token"
    if force:
        TOKENS.invalidate(key)

    def fetch():
        client_id = _env("DINGTALK_CLIENT_ID")
        client_secret = _env("DINGTALK_CLIENT_SECRET")
        if not (client_id and client_secret):
            raise RuntimeError("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET")
        resp = requests.post(
            f"{API_BASE}/v1.0/oauth2/accessToken",
            json={"appKey": client_id, "appSecret": client_secret},
            timeout=10,
        )
        data = resp.json() or {}
        if not data.get("accessToken"):
            raise RuntimeError(
                f"取钉钉 accessToken 失败：HTTP {resp.status_code} {str(data)[:200]}")
        return data["accessToken"], int(data.get("expireIn", 7200))

    return TOKENS.get(key, fetch)


def send(args):
    chat_id = str(args.get("chat_id") or "").strip()
    if not chat_id:
        return {"ok": False, "detail": "缺少 chat_id"}
    if args.get("kind") not in (None, "text"):
        return {"ok": False, "detail": "钉钉连接器不支持卡片动作"}
    text = str(args.get("text") or "")
    if not text:
        return {"ok": False, "detail": "内容为空"}
    if chat_id.startswith("cid"):
        return {"ok": False, "detail": "钉钉只支持单聊，群会话 ID 无法主动推送"}
    robot_code = _env("DINGTALK_ROBOT_CODE") or _env("DINGTALK_CLIENT_ID")
    if not robot_code:
        return {"ok": False, "detail": "缺少 DINGTALK_ROBOT_CODE / DINGTALK_CLIENT_ID"}
    last = ""
    for attempt in range(2):
        try:
            token = _access_token(force=(attempt == 1))
            resp = requests.post(
                f"{API_BASE}/v1.0/robot/oToMessages/batchSend",
                headers={
                    "x-acs-dingtalk-access-token": token,
                    "Content-Type": "application/json",
                },
                json={
                    "robotCode": robot_code,
                    "userIds": [chat_id],
                    "msgKey": "sampleText",
                    "msgParam": json.dumps({"content": text}, ensure_ascii=False),
                },
                timeout=12,
            )
        except Exception as exc:
            return {"ok": False, "detail": f"钉钉发送异常：{exc}"}
        if resp.status_code == 200:
            return {"ok": True, "detail": ""}
        last = f"钉钉 HTTP {resp.status_code} {resp.text[:200]}"
        if resp.status_code == 401 and attempt == 0:
            continue
        break
    return {"ok": False, "detail": last}


server = ConnectorServer("dingtalk", "1.0.0")
server.tool(
    "verify_inbound", "校验钉钉回调签名并归一化事件",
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
    "send", "发送钉钉单聊文本",
    {
        "type": "object",
        "properties": {
            "kind": {"type": "string"},
            "chat_id": {"type": "string"},
            "text": {"type": "string"},
        },
        "required": ["chat_id"],
    },
)(send)

if __name__ == "__main__":
    server.run()