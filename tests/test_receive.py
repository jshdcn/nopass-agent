"""统一 HTTP 入站回归：连接器协议接入、路由过滤与异常响应。"""
import base64
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(ROOT, "connectors", "wechat-service"))
sys.path.insert(0, os.path.join(ROOT, "connectors", "wecom"))

from connector_runtime import ConnectorManager  # noqa: E402
from receive import filter_routes, make_server, normalize_path  # noqa: E402
from wxcrypto import WXBizMsgCrypt  # noqa: E402
from crypto import WeComCrypto  # noqa: E402

ok = 0
bad = []
AES_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode().rstrip("=")


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        bad.append(name)
        print(f"  FAIL  {name}  {detail}")


def write_env(config_dir, name, text):
    path = os.path.join(config_dir, name)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "env"), "w", encoding="utf-8") as fh:
        fh.write(text)


print("== 路由配置 ==")
check("路径归一化", normalize_path("lark/") == "/lark"
      and normalize_path("/") == "/", normalize_path("lark/"))


class FakeNamesManager:
    def __init__(self, names):
        self._names = names

    def names(self):
        return list(self._names)


filtered = filter_routes(
    {"/lark": "feishu", "/dingtalk": "dingtalk", "/wechat": "wechat-service"},
    FakeNamesManager(["feishu"]),
)
check("只保留已安装连接器的路由", filtered == {"/lark": "feishu"}, filtered)
empty = filter_routes({"/lark": "feishu"}, FakeNamesManager([]))
check("未安装任何连接器时没有入站路由", empty == {}, empty)
kept = filter_routes({"/lark": "feishu"}, object())
check("无 names 接口的 manager 不做过滤", kept == {"/lark": "feishu"}, kept)

print("== 真实连接器 verify_inbound ==")
cfg_dir = tempfile.mkdtemp()
write_env(cfg_dir, "dingtalk",
          "DINGTALK_CLIENT_ID=ding_test\nDINGTALK_CLIENT_SECRET=ding_sec\n")
write_env(cfg_dir, "wechat-service",
          "WECHAT_SERVICE_APP_ID=wx_test\nWECHAT_SERVICE_APP_SECRET=wx_sec\n"
          f"WECHAT_SERVICE_TOKEN=wxtok\nWECHAT_SERVICE_ENCODING_AES_KEY={AES_KEY}\n")
write_env(cfg_dir, "wecom",
          f"WECOM_BOT_TOKEN=wctok\nWECOM_BOT_ENCODING_AES_KEY={AES_KEY}\n"
          "WECOM_BOT_ID=bot_wc\n")
manager = ConnectorManager(
    plugin_dir=os.path.join(ROOT, "connectors"),
    data_root=tempfile.mkdtemp(), config_dir=cfg_dir,
)

# 钉钉
ding_body = json.dumps({
    "msgtype": "text",
    "text": {"content": "钉钉你好"},
    "senderCorpId": "corp1",
    "senderStaffId": "staff1",
    "conversationType": "1",
    "conversationId": "cid_ignored",
    "msgId": "ding-msg-1",
}, ensure_ascii=False).encode("utf-8")
ts = str(int(time.time() * 1000))
ding_sign = base64.b64encode(hmac.new(
    b"ding_sec", f"{ts}\nding_sec".encode("utf-8"), hashlib.sha256).digest()).decode()
resp = manager.verify_inbound("dingtalk", {
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": ding_sign},
    "body_b64": base64.b64encode(ding_body).decode(),
})
check("钉钉回调验签并归一化单聊事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["sender"] == "corp1:staff1"
      and resp["events"][0]["chat_id"] == "staff1"
      and resp["events"][0]["text"] == "钉钉你好", resp)
resp = manager.verify_inbound("dingtalk", {
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": "bad"},
    "body_b64": base64.b64encode(ding_body).decode(),
})
check("钉钉错误签名被拒", resp["status"] == 403, resp)
old_sign = base64.b64encode(hmac.new(
    b"ding_sec", f"{ts}\n".encode("utf-8"), hashlib.sha256).digest()).decode()
resp = manager.verify_inbound("dingtalk", {
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": old_sign},
    "body_b64": base64.b64encode(ding_body).decode(),
})
check("钉钉少拼 appSecret 的旧签名被拒", resp["status"] == 403, resp)

# 微信服务号
wxcrypt = WXBizMsgCrypt("wxtok", AES_KEY, "wx_test")
wx_ts, wx_nonce = "1700000000", "wxnonce"
wx_sig = hashlib.sha1("".join(sorted(["wxtok", wx_ts, wx_nonce])).encode()).hexdigest()
resp = manager.verify_inbound("wechat-service", {
    "method": "GET", "path": "/wechat",
    "query": {"signature": [wx_sig], "timestamp": [wx_ts],
              "nonce": [wx_nonce], "echostr": ["echo_ok"]},
    "headers": {}, "body_b64": "",
})
check("微信服务号 GET 服务器验签", resp["status"] == 200
      and resp["body"] == "echo_ok", resp)
wx_xml = (
    "<xml><ToUserName><![CDATA[gh_1]]></ToUserName>"
    "<FromUserName><![CDATA[openid1]]></FromUserName>"
    "<CreateTime>1700000000</CreateTime>"
    "<MsgType><![CDATA[text]]></MsgType>"
    "<Content><![CDATA[微信你好]]></Content>"
    "<MsgId>1001</MsgId></xml>"
)
wx_enc = wxcrypt.encrypt(wx_xml)
wx_msg_sig = hashlib.sha1("".join(sorted(
    ["wxtok", wx_ts, wx_nonce, wx_enc])).encode()).hexdigest()
wx_outer = (
    "<xml><ToUserName><![CDATA[gh_1]]></ToUserName>"
    f"<Encrypt><![CDATA[{wx_enc}]]></Encrypt></xml>"
)
resp = manager.verify_inbound("wechat-service", {
    "method": "POST", "path": "/wechat",
    "query": {"msg_signature": [wx_msg_sig], "timestamp": [wx_ts],
              "nonce": [wx_nonce]},
    "headers": {},
    "body_b64": base64.b64encode(wx_outer.encode()).decode(),
})
check("微信服务号 POST 解密并归一化事件",
      resp["status"] == 200 and resp["body"] == "success"
      and len(resp["events"]) == 1
      and resp["events"][0]["sender"] == "openid1"
      and resp["events"][0]["text"] == "微信你好", resp)

# 企业微信
wccrypt = WeComCrypto("wctok", AES_KEY)
wc_echo = wccrypt.encrypt("hello")
wc_sig = wccrypt.signature(wx_ts, wx_nonce, wc_echo)
resp = manager.verify_inbound("wecom", {
    "method": "GET", "path": "/wecom",
    "query": {"msg_signature": [wc_sig], "timestamp": [wx_ts],
              "nonce": [wx_nonce], "echostr": [wc_echo]},
    "headers": {}, "body_b64": "",
})
check("企业微信 GET 回调验签解密", resp["status"] == 200
      and resp["body"] == "hello", resp)
wc_plain = json.dumps({
    "msgtype": "text",
    "text": {"content": "企微你好"},
    "from": {"userid": "u1"},
    "chatid": "c1",
    "msgid": "wc-msg-1",
    "aibotid": "bot_wc",
    "response_url": "https://example.invalid/response",
}, ensure_ascii=False)
wc_enc = wccrypt.encrypt(wc_plain)
wc_sig = wccrypt.signature(wx_ts, wx_nonce, wc_enc)
resp = manager.verify_inbound("wecom", {
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [wc_sig], "timestamp": [wx_ts],
              "nonce": [wx_nonce]},
    "headers": {},
    "body_b64": base64.b64encode(
        json.dumps({"encrypt": wc_enc}).encode()).decode(),
})
check("企业微信 POST 解密并归一化事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["sender"] == "u1"
      and resp["events"][0]["text"] == "企微你好", resp)

print("== 公共 receive HTTP 行为 ==")
received = []


class FakeManager:
    def names(self):
        return ["feishu"]

    def verify_inbound(self, connector, request):
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"connector": connector}),
            "events": [{"kind": "message", "text": "from-plugin"}],
        }


server = make_server(
    ("127.0.0.1", 0), FakeManager(),
    lambda connector, event: received.append((connector, event)),
    filter_routes({"/lark": "feishu", "/dingtalk": "dingtalk"},
                  FakeManager()),
)
port = server.server_address[1]
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()


def raw_http(request_bytes):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        sock.sendall(request_bytes)
        chunks = []
        while True:
            part = sock.recv(4096)
            if not part:
                break
            chunks.append(part)
    return b"".join(chunks)


try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/lark", data=b"{}", method="POST")
    body = urllib.request.urlopen(req, timeout=3).read()
    check("已安装连接器正常 ACK 并派发事件",
          json.loads(body).get("connector") == "feishu"
          and received == [("feishu", {"kind": "message", "text": "from-plugin"})],
          (body, received))
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/dingtalk",
                                   data=b"{}", method="POST"), timeout=3)
        missing_status = 200
    except urllib.error.HTTPError as exc:
        missing_status = exc.code
    check("未安装连接器的路径返回 404", missing_status == 404, missing_status)
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/lark",
                                   method="PUT"), timeout=3)
        put_status = 200
    except urllib.error.HTTPError as exc:
        put_status = exc.code
    check("不支持的方法返回 405", put_status == 405, put_status)
    health = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/health/", timeout=3).read()
    check("带尾斜杠的健康检查可用", health == b"ok", health)
    resp = raw_http(
        f"POST /lark HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n"
        f"Connection: close\r\n\r\n".encode())
    check("非法 Content-Length 返回 400", b" 400 " in resp.split(b"\r\n", 1)[0],
          resp[:80])
    resp = raw_http(
        f"POST /lark HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n"
        f"Connection: close\r\n\r\n".encode())
    check("超大请求体返回 413", b" 413 " in resp.split(b"\r\n", 1)[0],
          resp[:80])
finally:
    server.shutdown()
    server.server_close()

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)