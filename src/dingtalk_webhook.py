"""钉钉机器人 HTTP 回调协议。

端点只认 `DINGTALK_SIGN_SECRET`（未配置时退回 `DINGTALK_CLIENT_SECRET`）验签；
解密后从 payload 的 `robotCode` 取 bot_id，不按 bot 清单逐个试密钥。
"""
import base64
import hashlib
import hmac
import json
import os
import time

import dingtalk_crypto

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _sign_secret():
    return _env("DINGTALK_SIGN_SECRET") or _env("DINGTALK_CLIENT_SECRET")


def _query_one(query, key):
    """parse_qs 的值是列表，取第一个非空项。"""
    val = (query or {}).get(key)
    if isinstance(val, (list, tuple)):
        val = val[0] if val else ""
    return str(val or "").strip()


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


def _event_crypto():
    """事件订阅的三件套：签名 token、加密 aes_key、owner_key。"""
    token = _env("DINGTALK_TOKEN")
    aes_key = _env("DINGTALK_AES_KEY")
    # 应用级事件推送的 owner_key 是应用 AppKey；企业级才是 CorpId，可显式覆盖。
    owner_key = _env("DINGTALK_EVENT_OWNER") or _env("DINGTALK_CLIENT_ID")
    return token, aes_key, owner_key


def _verify_event_callback(args, data):
    """事件订阅回调：query 带 msg_signature/timestamp/nonce，体是 {"encrypt": ...}。

    与机器人消息回调不是一套协议，所以必须在 timestamp+sign 验签之前分流。
    URL 校验（EventType=check_url）和普通事件都要回加密的 success。
    """
    token, aes_key, owner_key = _event_crypto()
    if not (token and aes_key):
        return {"status": 500, "body": "event crypto not configured", "events": []}
    query = args.get("query") or {}
    msg_signature = _query_one(query, "msg_signature") or _query_one(query, "signature")
    timestamp = _query_one(query, "timestamp")
    nonce = _query_one(query, "nonce")
    encrypt_text = str(data.get("encrypt") or "").strip()
    if not (msg_signature and timestamp and nonce and encrypt_text):
        return {"status": 400, "body": "missing event signature", "events": []}
    if not dingtalk_crypto.verify_signature(
            token, timestamp, nonce, encrypt_text, msg_signature):
        return {"status": 403, "body": "forbidden", "events": []}
    try:
        plain = dingtalk_crypto.decrypt(aes_key, encrypt_text, owner_key)
    except ValueError as exc:
        return {"status": 400, "body": f"decrypt failed: {exc}", "events": []}
    try:
        payload = json.loads(plain)
    except Exception:
        payload = {}
    event_type = str((payload if isinstance(payload, dict) else {}).get("EventType") or "")
    reply = dingtalk_crypto.encrypted_reply(token, aes_key, owner_key)
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps(reply, ensure_ascii=False),
        "events": [],
        "event_type": event_type,
    }


def verify_inbound(args, secret=None):
    trace_id = str(args.get("trace_id") or "").strip()
    if not trace_id:
        for _k, _v in (args.get("headers") or {}).items():
            if str(_k).lower() == "x-trace-id":
                trace_id = str(_v or "").strip()
                break
    method = str(args.get("method") or "POST").upper()
    # 钉钉后台保存「机器人消息接收地址」时会先发 GET 探活，返回 200 才算地址合法；
    # 真正的消息推送仍是 POST，GET/HEAD 只做可达性应答，不产生事件。
    if method in ("GET", "HEAD"):
        return {"status": 200, "body": "ok", "events": []}
    if method != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    headers = args.get("headers") or {}
    try:
        raw = base64.b64decode(args.get("body_b64") or "")
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"status": 400, "body": "bad json", "events": []}
    if not isinstance(data, dict):
        return {"status": 400, "body": "bad json", "events": []}
    # 事件订阅是加密体，签名在 query 里；机器人消息是明文体，签名在 header 里。
    if "encrypt" in data:
        return _verify_event_callback(args, data)
    endpoint_secret = _sign_secret() if secret is None else str(secret)
    if not verify_signature(headers, endpoint_secret):
        return {"status": 403, "body": "forbidden", "events": []}

    bot_id = str(data.get("robotCode") or "").strip()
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
    if trace_id:
        event["trace_id"] = trace_id
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps({"success": True}),
        "events": [event],
    }
