"""微信服务器消息签名与 AES 加解密。"""
import base64
import hashlib
import os
import struct
import time
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class WXBizMsgCrypt:
    def __init__(self, token, encoding_aes_key, app_id):
        self.token = token
        self.app_id = app_id
        if len(encoding_aes_key) != 43:
            raise ValueError("EncodingAESKey 必须为 43 位")
        self.aes_key = base64.b64decode(encoding_aes_key + "=")

    @staticmethod
    def _sha1(*items):
        return hashlib.sha1("".join(sorted(items)).encode("utf-8")).hexdigest()

    def verify_url(self, signature, timestamp, nonce, echostr):
        expect = self._sha1(self.token, timestamp, nonce)
        if signature != expect:
            return None
        return echostr

    def verify_signature(self, signature, timestamp, nonce, msg_encrypt=None):
        items = [self.token, timestamp, nonce]
        if msg_encrypt is not None:
            items.append(msg_encrypt)
        return signature == self._sha1(*items)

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

    def decrypt(self, msg_encrypt):
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))
        decryptor = cipher.decryptor()
        raw = decryptor.update(base64.b64decode(msg_encrypt)) + decryptor.finalize()
        plain = self._unpad(raw)
        content = plain[16:]
        msg_len = struct.unpack("!I", content[:4])[0]
        xml = content[4:4 + msg_len].decode("utf-8")
        receive_id = content[4 + msg_len:].decode("utf-8")
        if receive_id != self.app_id:
            raise ValueError("receive_id 与 AppID 不匹配")
        return xml

    def encrypt(self, reply_xml):
        xml_bytes = reply_xml.encode("utf-8")
        buf = (os.urandom(16) + struct.pack("!I", len(xml_bytes)) + xml_bytes
               + self.app_id.encode("utf-8"))
        padder = padding.PKCS7(128).padder()
        padded = padder.update(buf) + padder.finalize()
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))
        encryptor = cipher.encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(encrypted).decode("utf-8")

    def pack_reply(self, reply_xml, nonce):
        encrypted = self.encrypt(reply_xml)
        timestamp = str(int(time.time()))
        signature = self._sha1(self.token, timestamp, nonce, encrypted)
        return (
            "<xml>"
            f"<Encrypt><![CDATA[{encrypted}]]></Encrypt>"
            f"<MsgSignature><![CDATA[{signature}]]></MsgSignature>"
            f"<TimeStamp>{timestamp}</TimeStamp>"
            f"<Nonce><![CDATA[{nonce}]]></Nonce>"
            "</xml>"
        )

    @staticmethod
    def parse_xml(xml_text):
        return ET.fromstring(xml_text)