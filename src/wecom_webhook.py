"""企业微信智能机器人 URL 回调协议与本地入口。"""
import base64
import json
import os

from receive import make_server
from wecom_crypto import WeComCrypto
from wecom_response_urls import put_response_url

CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"
CALLBACK_PATH = "/wecom"


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _qfirst(query, key):
    value = (query or {}).get(key)
    if isinstance(value, list):
        return value[0] if value else ""
    return str(value or "")


def _crypt():
    token = _env("WECOM_BOT_TOKEN")
    aes_key = _env("WECOM_BOT_ENCODING_AES_KEY")
    if not (token and aes_key):
        raise RuntimeError("缺少 WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY")
    return WeComCrypto(token, aes_key)


def _bot_id(payload):
    return str(payload.get("aibotid") or _env("WECOM_BOT_ID")
               or _env("WECHAT_BOT_ID"))


def text_from_payload(payload):
    msg_type = str(payload.get("msgtype") or "")
    if msg_type == "text":
        return str((payload.get("text") or {}).get("content") or "").strip()
    if msg_type == "mixed":
        for item in ((payload.get("mixed") or {}).get("msg_item") or []):
            if isinstance(item, dict) and item.get("msgtype") == "text":
                text = str((item.get("text") or {}).get("content") or "").strip()
                if text:
                    return text
    if msg_type == "voice":
        return str((payload.get("voice") or {}).get("content") or "").strip()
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
        if not crypt.verify_signature(
                _qfirst(query, "msg_signature"), _qfirst(query, "timestamp"),
                _qfirst(query, "nonce"), echo):
            return {"status": 403, "body": "forbidden", "events": []}
        try:
            return {"status": 200, "body": crypt.decrypt(echo), "events": []}
        except Exception:
            return {"status": 400, "body": "bad echostr", "events": []}
    if method != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    try:
        raw = base64.b64decode(args.get("body_b64") or "")
        outer = json.loads(raw.decode("utf-8"))
        encrypted = str(outer.get("encrypt") or "")
    except Exception:
        return {"status": 400, "body": "bad json", "events": []}
    if not encrypted or not crypt.verify_signature(
            _qfirst(query, "msg_signature"), _qfirst(query, "timestamp"),
            _qfirst(query, "nonce"), encrypted):
        return {"status": 403, "body": "forbidden", "events": []}
    try:
        payload = json.loads(crypt.decrypt(encrypted))
    except Exception:
        return {"status": 400, "body": "bad encrypt", "events": []}
    if not isinstance(payload, dict):
        return {"status": 400, "body": "bad payload", "events": []}
    ok_body = json.dumps(crypt.encrypt_response("success"), ensure_ascii=False)
    msg_type = str(payload.get("msgtype") or "")
    if msg_type == "event":
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": ok_body, "events": []}
    text = text_from_payload(payload)
    sender = str(((payload.get("from") or {}).get("userid")) or "").strip()
    chat_id = str(payload.get("chatid") or sender).strip()
    if not (text and sender and chat_id):
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": ok_body, "events": []}
    put_response_url(chat_id, payload.get("response_url") or "")
    event = {
        "kind": "message",
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": _bot_id(payload),
        "sender": sender,
        "chat_id": chat_id,
        "text": text,
        "reply_text": "",
        "dedup_key": str(payload.get("msgid") or ""),
        "confirm_supported": False,
    }
    return {"status": 200, "headers": {"Content-Type": "application/json"},
            "body": ok_body, "events": [event]}


class _LocalManager:
    def names(self):
        return ["wecom"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def make_webhook_server(host="127.0.0.1", port=9004, on_event=None):
    def _dispatch(connector, event):
        if on_event is not None:
            on_event(event)

    return make_server(
        (host, port), _LocalManager(), _dispatch,
        {CALLBACK_PATH: "wecom"},
    )