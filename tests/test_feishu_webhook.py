"""飞书连接器协议纯函数回归：验签、解密、URL 验证与事件归一化。"""
import base64
import hashlib
import json
import os
import sys

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "connectors", "feishu")
sys.path.insert(0, SRC)
import protocol as W  # noqa: E402

ok = 0
bad = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        bad.append(name)
        print(f"  FAIL  {name}  {detail}")


def encrypt_payload(key_str, payload):
    key = hashlib.sha256(key_str.encode("utf-8")).digest()
    iv = os.urandom(16)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + cipher.update(padded) + cipher.finalize()).decode()


print("== 签名 ==")
key = "encrypt-key"
body = b'{"encrypt":"abc"}'
sig = W.compute_signature("1700000000", "nonce", key, body)
check("签名可验证", W.verify_signature("1700000000", "nonce", sig, key, body) is True)
check("内容篡改被拒", W.verify_signature("1700000000", "nonce", sig, key, body + b"x") is False)
check("缺字段被拒", W.verify_signature("", "nonce", sig, key, body) is False)

print("== 加解密 ==")
enc = encrypt_payload(key, {"type": "url_verification", "challenge": "ch-1"})
plain = json.loads(W.decrypt_event(key, enc))
check("密文可解回 JSON", plain.get("challenge") == "ch-1", plain)
try:
    W.decrypt_event("bad", enc)
    wrong_key_rejected = False
except Exception:
    wrong_key_rejected = True
check("错误密钥被拒", wrong_key_rejected)

print("== URL 验证与 token ==")
payload = {"type": "url_verification", "challenge": "ch-9", "token": "tk"}
check("明文 URL 验证可识别",
      W.decrypt_url_verification("", payload) == payload)
check("加密 URL 验证可识别",
      W.decrypt_url_verification(key, {"encrypt": enc}) is not None)
check("token 匹配", W.verify_token({"header": {"token": "tk"}}, "tk") is True)
check("token 不匹配", W.verify_token({"header": {"token": "bad"}}, "tk") is False)

print("== 消息归一化 ==")
message = {
    "message_type": "text",
    "content": json.dumps({"text": "@_user_1 你好"}),
    "mentions": [{"key": "@_user_1"}],
    "message_id": "om_1",
    "chat_id": "oc_1",
    "parent_id": "",
    "upper_message_id": "",
    "root_id": "",
}
check("文本清理 mention", W.message_text(message) == "你好")
message["parent_id"] = "om_parent"
check("引用父消息 ID 提取", W.quoted_message_id(message) == "om_parent")
message["message_type"] = "image"
check("非文本消息为空", W.message_text(message) == "")

print("== 卡片回传 ==")
card_payload = {
    "event": {
        "operator": {"open_id": "ou_click"},
        "action": {"value": {"pid": "pid-9", "accept": "yes"}},
        "context": {"open_chat_id": "oc_chat"},
    },
}
card = W.card_action(card_payload)
check("卡片回传 pid/accept 解析",
      card and card["pid"] == "pid-9" and card["accept"] is True, card)
check("卡片回传会话/操作人保留",
      card and card["chat_id"] == "oc_chat" and card["sender"] == "ou_click", card)
check("非法卡片 value 返回 None", W.card_action({"event": {"action": {"value": {}}}}) is None)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)