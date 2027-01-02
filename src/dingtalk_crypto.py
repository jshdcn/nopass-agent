"""钉钉事件订阅回调的加解密（等价于官方 DingTalkCallbackCrypto）。

机器人消息回调走 `timestamp` + `sign` 明文验签；事件订阅走另一套：
请求体是 `{"encrypt": "..."}`，签名在 query 的 `msg_signature/timestamp/nonce`，
密钥是后台的「加密 aes_key」与「签名 token」，`owner_key` 为应用 AppKey。

本模块只做协议层：签名校验、AES-256-CBC 解密、返回 success 的加密结果。
"""
import base64
import hashlib
import secrets
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BLOCK_SIZE = 32
RANDOM_LEN = 16
MSG_LEN_SIZE = 4


def _decode_aes_key(aes_key):
    """后台的 aes_key 是 43 位，补一个 `=` 才是合法 base64，解出 32 字节。"""
    key = (aes_key or "").strip()
    if not key:
        raise ValueError("aes_key 未配置")
    raw = base64.b64decode(key + "=")
    if len(raw) != 32:
        raise ValueError(f"不合法的 aes_key：解出 {len(raw)} 字节，应为 32")
    return raw


def _pkcs7_pad(data):
    pad = BLOCK_SIZE - (len(data) % BLOCK_SIZE)
    if pad == 0:
        pad = BLOCK_SIZE
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data):
    if not data:
        raise ValueError("解密结果为空")
    pad = data[-1]
    if pad < 1 or pad > BLOCK_SIZE or pad > len(data):
        raise ValueError("解密结果 padding 非法")
    return data[:-pad]


def signature(token, timestamp, nonce, encrypt):
    """msg_signature = sha1(字典序拼接 token/timestamp/nonce/encrypt)。"""
    items = sorted([str(token), str(timestamp), str(nonce), str(encrypt)])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def verify_signature(token, timestamp, nonce, encrypt, provided):
    return secrets.compare_digest(
        signature(token, timestamp, nonce, encrypt), str(provided or ""))


def decrypt(aes_key, encrypt, owner_key=""):
    """解出事件明文 JSON 字符串。"""
    key = _decode_aes_key(aes_key)
    try:
        blob = base64.b64decode(encrypt)
    except Exception as exc:
        raise ValueError(f"encrypt 不是合法 base64: {exc}") from exc
    if not blob or len(blob) % 16:
        raise ValueError("密文长度非法")
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    dec = cipher.decryptor()
    plain = _pkcs7_unpad(dec.update(blob) + dec.finalize())
    if len(plain) < RANDOM_LEN + MSG_LEN_SIZE:
        raise ValueError("解密结果过短")
    (msg_len,) = struct.unpack(">I", plain[RANDOM_LEN:RANDOM_LEN + MSG_LEN_SIZE])
    start = RANDOM_LEN + MSG_LEN_SIZE
    end = start + msg_len
    if end > len(plain):
        raise ValueError("解密结果 msg_len 越界")
    if owner_key:
        got = plain[end:].decode("utf-8", "ignore")
        if got != owner_key:
            raise ValueError(f"计算解密文字 corpid 不匹配：{got}")
    return plain[start:end].decode("utf-8")


def encrypt(aes_key, text, owner_key=""):
    """把明文字符串加密成钉钉要求的 base64 密文。"""
    key = _decode_aes_key(aes_key)
    msg = str(text).encode("utf-8")
    body = (secrets.token_bytes(RANDOM_LEN)
            + struct.pack(">I", len(msg))
            + msg
            + (owner_key or "").encode("utf-8"))
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    enc = cipher.encryptor()
    blob = enc.update(_pkcs7_pad(body)) + enc.finalize()
    return base64.b64encode(blob).decode("ascii")


def encrypted_reply(token, aes_key, owner_key, text="success",
                    timestamp=None, nonce=None):
    """构造回给钉钉的加密 JSON：URL 校验与事件确认都必须回这个。"""
    ts = str(timestamp or int(time.time()))
    nc = str(nonce or secrets.token_hex(8))
    cipher_text = encrypt(aes_key, text, owner_key)
    return {
        "msg_signature": signature(token, ts, nc, cipher_text),
        "timeStamp": ts,
        "nonce": nc,
        "encrypt": cipher_text,
    }
