"""飞书 Webhook 验签/解密/事件转换纯函数。"""
import base64
import hashlib
import hmac
import json

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def compute_signature(timestamp, nonce, encrypt_key, body_bytes):
    sign_bytes = f"{timestamp}{nonce}{encrypt_key}".encode("utf-8") + body_bytes
    return hashlib.sha256(sign_bytes).hexdigest()


def verify_signature(timestamp, nonce, signature, encrypt_key, body_bytes):
    if not (timestamp and nonce and signature and encrypt_key):
        return False
    expected = compute_signature(timestamp, nonce, encrypt_key, body_bytes)
    return hmac.compare_digest(expected, signature)


def decrypt_event(encrypt_key, encrypt_b64):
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
    if not expected_token:
        return True
    header = payload.get("header") or {}
    got = header.get("token") or payload.get("token") or ""
    return hmac.compare_digest(str(got), str(expected_token))


def decrypt_url_verification(encrypt_key, probe):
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


def message_text(message):
    """im.message.receive_v1 的 message -> 喂给模型的文本；非文本返回空串。"""
    if (message.get("message_type") or "") != "text":
        return ""
    try:
        content = json.loads(message.get("content") or "{}")
    except Exception:
        return ""
    text = (content.get("text") or "").strip()
    for mention in message.get("mentions") or []:
        key = (mention or {}).get("key") or ""
        if key:
            text = text.replace(key, "")
    return text.strip()


def quoted_message_id(message):
    mid = message.get("message_id") or ""
    for field in ("parent_id", "upper_message_id", "root_id"):
        val = message.get(field) or ""
        if val and val != mid:
            return val
    return ""


def card_action(payload):
    event = payload.get("event") or {}
    action = event.get("action") or {}
    value = action.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return None
    if not isinstance(value, dict):
        return None
    pid = value.get("pid")
    if not isinstance(pid, str) or not pid:
        return None
    context = event.get("context") or {}
    operator = event.get("operator") or {}
    sender = operator.get("open_id") or event.get("open_id") or ""
    chat_id = context.get("open_chat_id") or ""
    if not sender:
        return None
    return {
        "kind": "card_action",
        "pid": pid,
        "accept": str(value.get("accept") or "").lower() == "yes",
        "sender": sender,
        "chat_id": chat_id,
        "confirm_supported": True,
    }


def build_confirm_card(action):
    pid = str(action.get("id") or "")
    text = str(action.get("text") or "")
    yes = str(action.get("yes") or "接受")
    no = str(action.get("no") or "拒绝")
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "命令确认"},
            "template": "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**待执行命令：**\n{text}"},
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": yes},
                        "type": "primary",
                        "value": {"pid": pid, "accept": "yes"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": no},
                        "type": "default",
                        "value": {"pid": pid, "accept": "no"},
                    },
                ],
            },
        ],
    }
    return json.dumps(card, ensure_ascii=False)
