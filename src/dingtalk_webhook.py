"""钉钉机器人 HTTP 回调协议与本地入口。

签名：Base64(HMAC-SHA256(key=appSecret, msg=timestamp + "\\n" + appSecret))；
timestamp 单位为毫秒，与当前时间相差超过 1 小时视为非法。
"""
import base64
import hashlib
import hmac
import json
import os
import time

from receive import make_server

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"
CALLBACK_PATH = "/dingtalk"


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def sign(timestamp, secret):
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}\n{secret}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_signature(headers, secret, now_ms=None):
    norm = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    timestamp = norm.get("timestamp", "")
    provided = norm.get("sign", "")
    if not (timestamp and provided and secret):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if now_ms is None:
        now_ms = time.time() * 1000
    if abs(now_ms - ts) > 60 * 60 * 1000:
        return False
    return hmac.compare_digest(sign(timestamp, secret), provided)


def _verify_sign(headers):
    return verify_signature(headers, _env("DINGTALK_CLIENT_SECRET"))


def _sender(data):
    corp_id = str(data.get("senderCorpId") or "").strip()
    staff_id = str(data.get("senderStaffId") or "").strip()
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
        return {"status": 400, "body": "encrypted callback not supported",
                "events": []}
    msg_type = str(data.get("msgtype") or data.get("msgType") or "")
    if msg_type != "text":
        return {"status": 200, "body": json.dumps({"success": True}),
                "events": []}
    text_obj = data.get("text") or {}
    text = str(text_obj.get("content") or "").strip()
    if not text:
        return {"status": 200, "body": json.dumps({"success": True}),
                "events": []}
    sender, staff_id = _sender(data)
    if not sender:
        return {"status": 200, "body": json.dumps({"success": True}),
                "events": []}
    conversation_id = str(data.get("conversationId") or "").strip()
    conversation_type = str(data.get("conversationType") or "").strip()
    chat_id = (staff_id if conversation_type in ("1", "single")
               else (conversation_id or staff_id))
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


class _LocalManager:
    def names(self):
        return ["dingtalk"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def make_webhook_server(host="127.0.0.1", port=9003, on_event=None):
    def _dispatch(connector, event):
        if on_event is not None:
            on_event(event)

    return make_server(
        (host, port), _LocalManager(), _dispatch,
        {CALLBACK_PATH: "dingtalk"},
    )