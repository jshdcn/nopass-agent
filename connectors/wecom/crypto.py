"""企业微信回调签名与 AES 加解密（URL 回调模式）。"""
import base64
import hashlib
import os
import struct
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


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