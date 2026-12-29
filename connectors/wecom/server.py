#!/usr/bin/env python3
"""企业微信智能机器人连接器插件：URL 回调模式，不带长连接。"""
import base64
import contextlib
import fcntl
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.environ.get("NOPASS_CORE_DIR", "/opt/nopass-agent"))
from connector_sdk import ConnectorServer  # noqa: E402
from crypto import WeComCrypto  # noqa: E402

CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"
RESPONSE_URL_TTL = 24 * 60 * 60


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


class ResponseUrls:
    """回调里的 response_url 只在该次回调响应中提供，必须随消息落盘复用。"""

    def __init__(self):
        data_dir = os.environ.get("PLUGIN_DATA") or "."
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "response_urls.json")
        self.lock_path = self.path + ".lock"

    @contextlib.contextmanager
    def _locked(self):
        with open(self.lock_path, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        tmp = f"{self.path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def put(self, chat_id, url):
        if not (chat_id and url):
            return
        with self._locked():
            data = self._load()
            data[str(chat_id)] = {
                "url": str(url),
                "expires_at": time.time() + RESPONSE_URL_TTL,
            }
            self._save(data)

    def get(self, chat_id):
        with self._locked():
            data = self._load()
            item = data.get(str(chat_id))
            if not isinstance(item, dict):
                return ""
            if time.time() >= float(item.get("expires_at") or 0):
                data.pop(str(chat_id), None)
                self._save(data)
                return ""
            return str(item.get("url") or "")


URLS = ResponseUrls()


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
    text = ""
    if msg_type == "text":
        text = str((payload.get("text") or {}).get("content") or "").strip()
    elif msg_type == "mixed":
        for item in ((payload.get("mixed") or {}).get("msg_item") or []):
            if isinstance(item, dict) and item.get("msgtype") == "text":
                text = str((item.get("text") or {}).get("content") or "").strip()
                if text:
                    break
    elif msg_type == "voice":
        text = str((payload.get("voice") or {}).get("content") or "").strip()
    sender = str(((payload.get("from") or {}).get("userid")) or "").strip()
    chat_id = str(payload.get("chatid") or sender).strip()
    if not (text and sender and chat_id):
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": ok_body, "events": []}
    URLS.put(chat_id, payload.get("response_url") or "")
    event = {
        "kind": "message",
        "channel": CHANNEL,
        "channel_key": CHANNEL_KEY,
        "bot_id": str(payload.get("aibotid") or _env("WECOM_BOT_ID")),
        "sender": sender,
        "chat_id": chat_id,
        "text": text,
        "reply_text": "",
        "dedup_key": str(payload.get("msgid") or ""),
        "confirm_supported": False,
    }
    return {"status": 200, "headers": {"Content-Type": "application/json"},
            "body": ok_body, "events": [event]}


def send(args):
    chat_id = str(args.get("chat_id") or "").strip()
    if not chat_id:
        return {"ok": False, "detail": "缺少 chat_id"}
    if args.get("kind") not in (None, "text"):
        action = args.get("action") or {}
        if action.get("type") != "text":
            return {"ok": False, "detail": "企业微信连接器暂不支持卡片动作"}
        text = str(action.get("text") or "")
    else:
        text = str(args.get("text") or "")
    if not text:
        return {"ok": False, "detail": "内容为空"}
    url = URLS.get(chat_id)
    if not url:
        return {"ok": False, "detail": "没有可用 response_url，请先给机器人发一条消息"}
    try:
        resp = requests.post(
            url,
            json={"msgtype": "markdown", "markdown": {"content": text}},
            timeout=12,
        )
    except Exception as exc:
        return {"ok": False, "detail": f"企业微信发送异常：{exc}"}
    try:
        data = resp.json() or {}
    except ValueError:
        data = {}
    if resp.status_code != 200:
        return {"ok": False, "detail": f"企业微信 HTTP {resp.status_code}"}
    errcode = data.get("errcode", 0)
    if errcode not in (0, None):
        return {"ok": False, "detail": f"企业微信发送失败 errcode={errcode}"}
    return {"ok": True, "detail": ""}


server = ConnectorServer("wecom", "1.0.0")
server.tool(
    "verify_inbound", "校验企业微信 URL 回调并归一化事件",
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
    "send", "通过回调 response_url 回复企业微信消息",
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