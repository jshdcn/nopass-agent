"""钉钉机器人 HTTP 回调协议。

端点只认 `DINGTALK_SIGN_SECRET`（未配置时退回 `DINGTALK_CLIENT_SECRET`）验签；
解密后从 payload 的 `robotCode` 取 bot_id，不按 bot 清单逐个试密钥。
"""
import base64
import hashlib
import hmac
import json
import time

import endpoints
from bot_identity import channel_key, extract_bot_id

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"


def _endpoint_env():
    return endpoints.endpoint_env(channel_key(CHANNEL_KEY))


def _sign_secret():
    env = _endpoint_env()
    return (str(env.get("DINGTALK_SIGN_SECRET") or "").strip()
            or str(env.get("DINGTALK_CLIENT_SECRET") or "").strip())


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


def _verify_sign(headers, secret=None):
    return verify_signature(
        headers, secret if secret is not None else _sign_secret())


def _sender(data):
    corp_id = str(data.get("senderCorpId") or "").strip()
    staff_id = str(data.get("senderStaffId") or "").strip()
    if not (corp_id and staff_id):
        return "", ""
    return f"{corp_id}:{staff_id}", staff_id


def verify_inbound(args, secret=None):
    if args.get("method") != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    headers = args.get("headers") or {}
    endpoint_secret = _sign_secret() if secret is None else str(secret)
    if not verify_signature(headers, endpoint_secret):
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

    bot_id = extract_bot_id(CHANNEL_KEY, data)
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
    corp_id = str(data.get("senderCorpId") or "").strip()
    conversation_id = str(data.get("conversationId") or "").strip()
    conversation_type = str(data.get("conversationType") or "").strip()
    chat_id = (staff_id if conversation_type in ("1", "single")
               else (conversation_id or staff_id))
    event = {
        "kind": "message",
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": bot_id,
        "sender": sender,
        "corp_id": corp_id,
        "user_id": staff_id,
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
