"""飞书 Webhook 模式：验签、解密与事件报文转换（纯函数，便于离线测试）。

网关只认端点配置里的 Encrypt Key / Verification Token，不按 bot 清单逐个尝试。
解密成功后从报文 header.app_id 取出 bot_id，交给业务层；未知 bot_id 不在这里拒绝。
"""
import base64
import hashlib
import hmac
import json
import os
from types import SimpleNamespace

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def compute_signature(timestamp, nonce, encrypt_key, body_bytes):
    """飞书 Webhook 签名：sha256(timestamp + nonce + encrypt_key + 原始 body)。"""
    sign_bytes = f"{timestamp}{nonce}{encrypt_key}".encode("utf-8") + body_bytes
    return hashlib.sha256(sign_bytes).hexdigest()


def verify_signature(timestamp, nonce, signature, encrypt_key, body_bytes):
    """校验飞书签名；缺字段或 Encrypt Key 为空一律拒绝。"""
    if not (timestamp and nonce and signature and encrypt_key):
        return False
    expected = compute_signature(timestamp, nonce, encrypt_key, body_bytes)
    return hmac.compare_digest(expected, signature)


def decrypt_event(encrypt_key, encrypt_b64):
    """解密飞书 Encrypt Key 密文，返回明文字符串。"""
    if not encrypt_key or not encrypt_b64:
        raise ValueError("encrypt_key / encrypt_b64 不能为空")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    raw = base64.b64decode(encrypt_b64)
    if len(raw) < 32:
        raise ValueError("密文长度不足")
    iv, ciphertext = raw[:16], raw[16:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 16 or padded[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("PKCS7 填充非法")
    return padded[:-pad_len].decode("utf-8")


def verify_token(payload, expected_token):
    """Verification Token 校验；未配置 expected_token 时放行。"""
    if not expected_token:
        return True
    header = payload.get("header") or {}
    got = header.get("token") or payload.get("token") or ""
    return hmac.compare_digest(str(got), str(expected_token))


def decrypt_url_verification(encrypt_key, probe):
    """探查 URL 验证请求，返回解密后的 payload；不是验证请求返回 None。"""
    if not isinstance(probe, dict):
        return None
    if encrypt_key and "encrypt" in probe:
        try:
            payload = json.loads(decrypt_event(encrypt_key, probe.get("encrypt", "")))
        except Exception:
            return None
    elif "encrypt" not in probe:
        payload = probe
    else:
        return None
    if isinstance(payload, dict) and payload.get("type") == "url_verification":
        return payload
    return None


def to_message_data(payload):
    """飞书 im.message.receive_v1 JSON -> 与 lark SDK event 同形的对象。"""
    event = payload.get("event") or {}
    sender = event.get("sender") or {}
    sender_id = sender.get("sender_id") or {}
    message = event.get("message") or {}
    mentions = [
        SimpleNamespace(key=(m or {}).get("key", ""))
        for m in (message.get("mentions") or [])
    ]
    return SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id=sender_id.get("open_id", "") or ""),
                sender_type=sender.get("sender_type", "") or "",
            ),
            message=SimpleNamespace(
                message_id=message.get("message_id", "") or "",
                chat_id=message.get("chat_id", "") or "",
                message_type=message.get("message_type", "text") or "text",
                content=message.get("content", "") or "",
                mentions=mentions,
                parent_id=message.get("parent_id", "") or "",
                upper_message_id=message.get("upper_message_id", "") or "",
                root_id=message.get("root_id", "") or "",
            ),
        )
    )


def to_card_data(payload):
    """飞书 card.action.trigger JSON -> 与 lark SDK event 同形的对象。"""
    event = payload.get("event") or {}
    operator = event.get("operator") or {}
    action = event.get("action") or {}
    context = event.get("context") or {}
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(
                open_id=operator.get("open_id", "") or event.get("open_id", "") or "",
            ),
            action=SimpleNamespace(value=action.get("value")),
            context=SimpleNamespace(
                open_chat_id=context.get("open_chat_id", "") or "",
                open_message_id=context.get("open_message_id", "") or "",
            ),
        )
    )


CHANNEL = "飞书"
CHANNEL_KEY = "feishu"


def _env(key, default=""):
    return (os.environ.get(key) or default).strip()


def _endpoint_keys(encrypt_key=None, verification_token=None):
    return (
        str(encrypt_key if encrypt_key is not None else _env("FEISHU_ENCRYPT_KEY")),
        str(verification_token if verification_token is not None
            else _env("FEISHU_VERIFICATION_TOKEN")),
    )


def verify_inbound(args, encrypt_key=None, verification_token=None):
    """校验一条飞书 HTTP 回调，返回响应与待处理事件。

    只使用端点唯一的 Encrypt Key / Verification Token，不遍历机器人配置。
    解密后从 header.app_id 取 bot_id；未知 bot_id 原样交给业务层。
    """
    trace_id = str(args.get("trace_id") or "").strip()
    if not trace_id:
        for _k, _v in (args.get("headers") or {}).items():
            if str(_k).lower() == "x-trace-id":
                trace_id = str(_v or "").strip()
                break
    if args.get("method") != "POST":
        return {"status": 405, "body": "method not allowed", "events": []}
    try:
        raw = base64.b64decode(args.get("body_b64") or "")
        outer = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"status": 400, "body": "bad json", "events": []}
    if not isinstance(outer, dict):
        return {"status": 400, "body": "bad json", "events": []}

    key, token = _endpoint_keys(encrypt_key, verification_token)
    headers = args.get("headers") or {}

    # URL 验证：飞书后台保存回调地址时会发，官方请求不带签名头。
    verify_payload = decrypt_url_verification(key, outer)
    if verify_payload is not None:
        if not verify_token(verify_payload, token):
            return {"status": 403, "body": "forbidden", "events": []}
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(
                {"challenge": verify_payload.get("challenge", "")},
                ensure_ascii=False),
            "events": [],
        }
    if not key and "encrypt" not in outer and outer.get("type") == "url_verification":
        if not verify_token(outer, token):
            return {"status": 403, "body": "forbidden", "events": []}
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps({"challenge": outer.get("challenge", "")},
                               ensure_ascii=False),
            "events": [],
        }

    timestamp = headers.get("x-lark-request-timestamp", "")
    nonce = headers.get("x-lark-request-nonce", "")
    signature = headers.get("x-lark-signature", "")
    if not verify_signature(timestamp, nonce, signature, key, raw):
        return {"status": 403, "body": "forbidden", "events": []}
    if "encrypt" in outer:
        try:
            payload = json.loads(decrypt_event(key, outer.get("encrypt", "")))
        except Exception:
            return {"status": 400, "body": "bad encrypt", "events": []}
    else:
        payload = outer
    if not isinstance(payload, dict) or not verify_token(payload, token):
        return {"status": 403, "body": "forbidden", "events": []}

    header = payload.get("header") or {}
    bot_id = str(header.get("app_id") or "").strip()
    event_type = header.get("event_type") or ""
    if event_type == "im.message.receive_v1":
        if not bot_id:
            return {"status": 403, "body": "missing app_id", "events": []}
        event = {"kind": "message", "payload": payload, "bot_id": bot_id}
        if trace_id:
            event["trace_id"] = trace_id
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps({"code": 0}),
            "events": [event],
        }
    if event_type == "card.action.trigger":
        if not bot_id:
            return {"status": 403, "body": "missing app_id", "events": []}
        event = {"kind": "card_action", "payload": payload, "bot_id": bot_id}
        if trace_id:
            event["trace_id"] = trace_id
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(
                {"toast": {"type": "info", "content": "已收到"}},
                ensure_ascii=False),
            "events": [event],
        }
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps({"code": 0}),
        "events": [],
    }
