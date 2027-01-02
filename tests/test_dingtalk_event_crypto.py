"""钉钉事件订阅回调（加密体 + msg_signature）加解密与验签回归。"""
import base64
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
SRC = INSTALLED if os.path.isfile(os.path.join(INSTALLED, "dingtalk_crypto.py")) else os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import dingtalk_crypto as DC
import dingtalk_webhook as DW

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


AES_KEY = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"  # 43 位示例值
TOKEN = "test_token_not_a_real_secret_0123456789abcdefghij"
OWNER = "dinguaafseut8auhpk8f"


def _args(encrypt, signature="", ts="1700000000", nonce="abc123", body=None):
    payload = body if body is not None else {"encrypt": encrypt}
    return {
        "method": "POST",
        "path": "/dingtalk",
        "query": {"msg_signature": [signature], "timestamp": [ts], "nonce": [nonce]},
        "headers": {"content-type": "application/json"},
        "body_b64": base64.b64encode(
            json.dumps(payload).encode("utf-8")).decode("ascii"),
    }


print("== 加解密往返 ==")
_plain = '{"EventType":"check_url"}'
_cipher = DC.encrypt(AES_KEY, _plain, OWNER)
check("加密后能解回原文", DC.decrypt(AES_KEY, _cipher, OWNER) == _plain)
check("密文非空且为 base64", len(base64.b64decode(_cipher)) > 0)
try:
    DC.decrypt(AES_KEY, _cipher, "wrong_corp")
    check("owner_key 不匹配应报错", False, "未抛异常")
except ValueError as exc:
    check("owner_key 不匹配应报错", "corpid" in str(exc), str(exc))

print("== 官方测试向量互操作 ==")
# 取自钉钉开放平台「配置事件推送方式」文档里的固定示例：
# 用同一组 token/aes_key/owner_key，官方期望解出 success，
# 且 msg_signature 应为 9a95a004dd16f5c307e849b994173f76aa26e5eb。
_VEC_TOKEN = "123456"
_VEC_AES = "1234567890123456789012345678901234567890123"
_VEC_OWNER = "dingsnotzck6pm5veliw"
_VEC_TS = "1614767836"
_VEC_NONCE = "A7Co0cJLMzIDtMMI"
_VEC_ENC = ("YvkvaGe4hQxd3VxRmEty0dVlnCOAqwf56xwTRHDHoOURqhal"
            "bmBJQk5FNcRk42Gl5T0YQXZNwpwWSm1xAFJ5ZA==")
check("官方向量解密得到 success",
      DC.decrypt(_VEC_AES, _VEC_ENC, _VEC_OWNER) == "success")
check("官方向量签名一致",
      DC.signature(_VEC_TOKEN, _VEC_TS, _VEC_NONCE, _VEC_ENC)
      == "9a95a004dd16f5c307e849b994173f76aa26e5eb")

print()
print("== 事件订阅验签与响应 ==")
_cipher = DC.encrypt(AES_KEY, _plain, OWNER)
_sig = DC.signature(TOKEN, "1700000000", "abc123", _cipher)

os.environ["DINGTALK_TOKEN"] = TOKEN
os.environ["DINGTALK_AES_KEY"] = AES_KEY
os.environ["DINGTALK_CLIENT_ID"] = OWNER

_res = DW.verify_inbound(_args(_cipher, _sig))
check("check_url 返回 200", _res.get("status") == 200, str(_res.get("status")))
_reply = json.loads(_res.get("body") or "{}")
check("响应含 msg_signature/timeStamp/nonce/encrypt",
      all(k in _reply for k in ("msg_signature", "timeStamp", "nonce", "encrypt")))
check("响应能解回 success",
      DC.decrypt(AES_KEY, _reply.get("encrypt", ""), OWNER) == "success")

_res_bad = DW.verify_inbound(_args(_cipher, "deadbeef"))
check("签名错误返回 403", _res_bad.get("status") == 403, str(_res_bad.get("status")))

_res_none = DW.verify_inbound({**_args(_cipher, _sig), "query": {}})
check("缺签名参数返回 400", _res_none.get("status") == 400, str(_res_none.get("status")))

os.environ.pop("DINGTALK_AES_KEY", None)
_res_unset = DW.verify_inbound(_args(_cipher, _sig))
check("未配置 aes_key 返回 500", _res_unset.get("status") == 500, str(_res_unset.get("status")))
os.environ["DINGTALK_AES_KEY"] = AES_KEY

print()
print("== 机器人消息路径不受影响 ==")
_msg_body = {"robotCode": OWNER, "msgtype": "text",
             "text": {"content": "hi"}, "senderCorpId": "corp",
             "senderStaffId": "staff", "conversationType": "1",
             "conversationId": "", "msgId": "m1"}
_args_msg = _args("", "x", body=_msg_body)
_res_msg = DW.verify_inbound(_args_msg)
check("明文消息缺 timestamp+sign 仍返回 403",
      _res_msg.get("status") == 403, str(_res_msg.get("status")))

_get = DW.verify_inbound({"method": "GET", "path": "/dingtalk", "query": {},
                          "headers": {}, "body_b64": ""})
check("GET 探活仍返回 200", _get.get("status") == 200)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
