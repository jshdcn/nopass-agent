"""微信消息签名与加解密（安全模式），仅依赖已安装的 cryptography。"""
import base64
import hashlib
import os
import socket
import struct
import time
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding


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
        """微信/PKCS#7 去填充。

        微信官方加解密库用的是全块填充：当待填充字节数正好等于块长(16)
        时会再补一整块，因此填充值可能到 32。cryptography 的
        PKCS7(128).unpadder() 只接受 1~16，会误报 Invalid padding bytes。
        这里按最后一个字节的值直接切掉并校验一致性，兼容 1~32。
        """
        if not raw:
            raise ValueError("空密文")
        n = raw[-1]
        if not 1 <= n <= 32 or n > len(raw):
            raise ValueError("非法填充长度")
        if raw[-n:] != bytes([n]) * n:
            raise ValueError("填充字节不一致")
        return raw[:-n]

    def decrypt(self, msg_encrypt):
        xml, receive_id = self.decrypt_with_appid(msg_encrypt)
        if receive_id != self.app_id:
            raise ValueError("receive_id 与 AppID 不匹配")
        return xml

    def decrypt_with_appid(self, msg_encrypt):
        """只按端点密钥解密，返回 (xml, receive_id)；app_id 交给业务层。"""
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))
        decryptor = cipher.decryptor()
        raw = decryptor.update(base64.b64decode(msg_encrypt)) + decryptor.finalize()
        plain = self._unpad(raw)
        content = plain[16:]
        msg_len = struct.unpack("!I", content[:4])[0]
        xml = content[4:4 + msg_len].decode("utf-8")
        receive_id = content[4 + msg_len:].decode("utf-8")
        return xml, receive_id

    def encrypt(self, reply_xml):
        xml_bytes = reply_xml.encode("utf-8")
        buf = os.urandom(16) + struct.pack("!I", len(xml_bytes)) + xml_bytes + self.app_id.encode("utf-8")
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
