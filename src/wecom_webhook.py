"""企业微信智能机器人 URL 回调协议。

端点只认实例配置里的 WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY，解密一次。
bot_id 从明文报文的 aibotid 取；不按 bot 配置逐个试 key，也不拿实例配置兜底冒充。
"""
import base64
import hashlib
import json
import os
import struct
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wecom_card import card_action_from_payload

CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"


class WeComCrypto:
    def __init__(self, token, encoding_aes_key):
        self.token = token
        if len(encoding_aes_key) != 43:
            raise ValueError("EncodingAESKey 必须为 43 位")
        self.aes_key = base64.b64decode(encoding_aes_key + "=")

    @staticmethod
    def _sha1(*items):
        return hashlib.sha1("".join(sorted(items)).encode("utf-8")).hexdigest()

    def signature(self, timestamp, nonce, encrypted):
        return self._sha1(self.token, str(timestamp), str(nonce), encrypted)

    def verify_signature(self, signature, timestamp, nonce, encrypted):
        if not (signature and timestamp and nonce and encrypted):
            return False
        return signature == self.signature(timestamp, nonce, encrypted)

    @staticmethod
    def _unpad(raw):
        if not raw:
            raise ValueError("空密文")
        n = raw[-1]
        if not 1 <= n <= 32 or n > len(raw):
            raise ValueError("非法填充长度")
        if raw[-n:] != bytes([n]) * n:
            raise ValueError("填充字节不一致")
        return raw[:-n]

    def decrypt(self, encrypted):
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))
        decryptor = cipher.decryptor()
        raw = decryptor.update(base64.b64decode(encrypted)) + decryptor.finalize()
        plain = self._unpad(raw)
        content = plain[16:]
        msg_len = struct.unpack("!I", content[:4])[0]
        return content[4:4 + msg_len].decode("utf-8")

    def encrypt(self, plain_text, receive_id=""):
        body = plain_text.encode("utf-8")
        buf = (os.urandom(16) + struct.pack("!I", len(body)) + body
               + receive_id.encode("utf-8"))
        padder = padding.PKCS7(128).padder()
        padded = padder.update(buf) + padder.finalize()
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))
        encryptor = cipher.encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(encrypted).decode("utf-8")

    def encrypt_response(self, plain_text):
        encrypted = self.encrypt(plain_text)
        timestamp = str(int(time.time()))
        nonce = os.urandom(8).hex()
        signature = self.signature(timestamp, nonce, encrypted)
        return {
            "encrypt": encrypted,
            "msgsignature": signature,
            "timestamp": int(timestamp),
            "nonce": nonce,
        }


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


def _bot_id_from_payload(payload):
    return str(payload.get("aibotid") or "").strip()


def verify_inbound(args):
    trace_id = str(args.get("trace_id") or "").strip()
    if not trace_id:
        for _k, _v in (args.get("headers") or {}).items():
            if str(_k).lower() == "x-trace-id":
                trace_id = str(_v or "").strip()
                break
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
    if not encrypted:
        return {"status": 403, "body": "forbidden", "events": []}
    if not crypt.verify_signature(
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
    bot_id = _bot_id_from_payload(payload)
    msg_type = str(payload.get("msgtype") or "")
    if msg_type == "event":
        action = card_action_from_payload(payload)
        sender = str(((payload.get("from") or {}).get("userid")) or "").strip()
        chat_id = str(payload.get("chatid") or "").strip()
        if action and sender:
            event = {
                "kind": "card_action",
                "channel": CHANNEL,
                "channel_key": CHANNEL_KEY,
                "bot_id": bot_id,
                "sender": sender,
                "chat_id": chat_id,
                "pid": action["pid"],
                "accept": action["accept"],
                "task_id": action["task_id"],
                "dedup_key": str(payload.get("msgid") or ""),
                "response_url": str(payload.get("response_url") or ""),
                "confirm_supported": True,
            }
            if trace_id:
                event["trace_id"] = trace_id
            return {"status": 200, "headers": {"Content-Type": "application/json"},
                    "body": ok_body, "events": [event]}
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": ok_body, "events": []}
    text = text_from_payload(payload)
    sender = str(((payload.get("from") or {}).get("userid")) or "").strip()
    chat_id = str(payload.get("chatid") or "").strip()
    if not (text and sender):
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": ok_body, "events": []}
    event = {
        "kind": "message",
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": bot_id,
        "sender": sender,
        "chat_id": chat_id,
        "text": text,
        "reply_text": "",
        "dedup_key": str(payload.get("msgid") or ""),
        "response_url": str(payload.get("response_url") or ""),
        "confirm_supported": True,
    }
    if trace_id:
        event["trace_id"] = trace_id
    return {"status": 200, "headers": {"Content-Type": "application/json"},
            "body": ok_body, "events": [event]}
