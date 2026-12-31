"""飞书 Webhook 模式离线回归：验签、解密、URL 验证与事件转换。"""
import base64
import hashlib
import json
import os
import sys

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "feishu_webhook.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

import feishu_card
import feishu_webhook as W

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
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(padded) + enc.finalize()
    return base64.b64encode(iv + ciphertext).decode("ascii")


print("== 签名 ==")
key = "test-encrypt-key"
ts, nonce = "1798400000", "nonce-abc"
body = b'{"encrypt":"abc"}'
sig = W.compute_signature(ts, nonce, key, body)
check("签名公式为 sha256(timestamp+nonce+key+body)",
      sig == hashlib.sha256((ts + nonce + key).encode() + body).hexdigest())
check("正确签名通过", W.verify_signature(ts, nonce, sig, key, body))
check("错误签名拒绝", not W.verify_signature(ts, nonce, "bad", key, body))
check("缺 Encrypt Key 拒绝", not W.verify_signature(ts, nonce, sig, "", body))
check("缺签名头拒绝", not W.verify_signature(ts, nonce, "", key, body))

print("== 加解密 ==")
payload = {"schema": "2.0", "header": {"event_type": "im.message.receive_v1"},
           "event": {"message": {"content": '{"text":"你好"}'}}}
cipher = encrypt_payload(key, payload)
check("解密还原原始 JSON", json.loads(W.decrypt_event(key, cipher)) == payload)
try:
    W.decrypt_event(key, "not-base64")
    check("坏密文抛异常", False)
except Exception:
    check("坏密文抛异常", True)

print("== URL 验证 ==")
plain_verify = {"type": "url_verification", "challenge": "ch-123", "token": "tok-1"}
check("明文 URL 验证识别", W.decrypt_url_verification(key, plain_verify) == plain_verify)
enc_verify = {"encrypt": encrypt_payload(key, plain_verify)}
check("加密 URL 验证识别", W.decrypt_url_verification(key, enc_verify) == plain_verify)
check("普通事件不误判为 URL 验证",
      W.decrypt_url_verification(key, {"header": {"event_type": "im.message.receive_v1"}}) is None)
check("token 正确通过", W.verify_token(plain_verify, "tok-1"))
check("header token 正确通过",
      W.verify_token({"header": {"token": "tok-2"}}, "tok-2"))
check("token 错误拒绝", not W.verify_token(plain_verify, "wrong"))
check("未配置 token 放行", W.verify_token(plain_verify, ""))

print("== 消息事件转换 ==")
msg_payload = {
    "schema": "2.0",
    "header": {"event_type": "im.message.receive_v1", "event_id": "ev-1"},
    "event": {
        "sender": {"sender_id": {"open_id": "ou_test"}, "sender_type": "user"},
        "message": {
            "message_id": "om_1", "chat_id": "oc_1", "message_type": "text",
            "content": '{"text":"@_user_1 hi"}',
            "mentions": [{"key": "@_user_1", "name": "bot"}],
            "parent_id": "", "root_id": "om_root",
        },
    },
}
data = W.to_message_data(msg_payload)
check("sender open_id 转换", data.event.sender.sender_id.open_id == "ou_test")
check("sender_type 转换", data.event.sender.sender_type == "user")
check("message_id/chat_id 转换",
      data.event.message.message_id == "om_1" and data.event.message.chat_id == "oc_1")
check("mentions 转换", data.event.message.mentions[0].key == "@_user_1")
check("root_id 保留", data.event.message.root_id == "om_root")

print("== 卡片回传转换 ==")
card_payload = {
    "schema": "2.0",
    "header": {"event_type": "card.action.trigger"},
    "event": {
        "operator": {"open_id": "ou_click"},
        "action": {"value": {"pid": "pid-9", "accept": "yes"}},
        "context": {"open_chat_id": "oc_chat", "open_message_id": "om_card"},
    },
}
card_data = W.to_card_data(card_payload)
pid, accept = feishu_card.parse_card_action(card_data)
check("卡片回传 pid/accept 解析", pid == "pid-9" and accept is True, (pid, accept))
check("卡片回传会话 ID 保留", card_data.event.context.open_chat_id == "oc_chat")
check("卡片回传操作人保留", card_data.event.operator.open_id == "ou_click")

print("== HTTP 回调接入 ==")
os.environ["FEISHU_ENCRYPT_KEY"] = key
os.environ["FEISHU_VERIFICATION_TOKEN"] = "tok-url"
url_body = json.dumps({
    "type": "url_verification", "challenge": "ch-123", "token": "tok-url",
}).encode()
resp = W.verify_inbound({
    "method": "POST", "path": "/lark", "query": {}, "headers": {},
    "body_b64": base64.b64encode(url_body).decode(),
})
check("URL 验证返回 challenge",
      resp["status"] == 200
      and json.loads(resp["body"]) == {"challenge": "ch-123"}, resp)

signed_msg = json.loads(json.dumps(msg_payload))
signed_msg["header"]["token"] = "tok-url"
signed_msg["header"]["app_id"] = "cli_test"
msg_raw = json.dumps(signed_msg, ensure_ascii=False).encode()
msg_ts, msg_nonce = "1798400001", "nonce-msg"
msg_sig = W.compute_signature(msg_ts, msg_nonce, key, msg_raw)
resp = W.verify_inbound({
    "method": "POST", "path": "/lark", "query": {},
    "headers": {"x-lark-request-timestamp": msg_ts,
                "x-lark-request-nonce": msg_nonce,
                "x-lark-signature": msg_sig},
    "body_b64": base64.b64encode(msg_raw).decode(),
})
check("消息事件验签后返回待处理事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["kind"] == "message"
      and resp["events"][0]["payload"]["header"]["event_type"]
      == "im.message.receive_v1", resp)

resp = W.verify_inbound({
    "method": "POST", "path": "/lark", "query": {},
    "headers": {"x-lark-request-timestamp": msg_ts,
                "x-lark-request-nonce": msg_nonce,
                "x-lark-signature": "bad"},
    "body_b64": base64.b64encode(msg_raw).decode(),
})
check("事件验签失败返回 403", resp["status"] == 403, resp)

signed_card = json.loads(json.dumps(card_payload))
signed_card["header"]["token"] = "tok-url"
signed_card["header"]["app_id"] = "cli_test"
card_raw = json.dumps(signed_card, ensure_ascii=False).encode()
card_ts, card_nonce = "1798400002", "nonce-card"
card_sig = W.compute_signature(card_ts, card_nonce, key, card_raw)
resp = W.verify_inbound({
    "method": "POST", "path": "/lark", "query": {},
    "headers": {"x-lark-request-timestamp": card_ts,
                "x-lark-request-nonce": card_nonce,
                "x-lark-signature": card_sig},
    "body_b64": base64.b64encode(card_raw).decode(),
})
check("卡片回传返回待处理事件与 toast",
      resp["status"] == 200
      and json.loads(resp["body"]) == {
          "toast": {"type": "info", "content": "已收到"}}
      and resp["events"][0]["kind"] == "card_action", resp)
os.environ.pop("FEISHU_VERIFICATION_TOKEN", None)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
