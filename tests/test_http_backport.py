"""HTTP 入站 backport 回归：统一 receive、钉钉/企微 HTTP 回调与企微 response_url。"""
import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "receive.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

import deliver as D  # noqa: E402
import dingtalk_webhook as DW  # noqa: E402

# 离线测试不依赖钉钉/企微原生 SDK；常驻服务模块只做导入占位。
_ding = types.ModuleType("dingtalk_stream")
class _AckMessage:
    STATUS_OK = 200
class _ChatbotHandler:
    pass
class _ChatbotMessage:
    pass
class _Credential:
    def __init__(self, *args, **kwargs):
        pass
class _DingTalkStreamClient:
    def __init__(self, *args, **kwargs):
        pass
_ding.AckMessage = _AckMessage
_ding.ChatbotHandler = _ChatbotHandler
_ding.ChatbotMessage = _ChatbotMessage
_ding.Credential = _Credential
_ding.DingTalkStreamClient = _DingTalkStreamClient
sys.modules["dingtalk_stream"] = _ding

_aibot = types.ModuleType("aibot")
class _Stub:
    def __init__(self, *args, **kwargs):
        pass
_aibot.WSClient = _Stub
_aibot.WSClientOptions = _Stub
_aibot.generate_req_id = lambda: "req"
sys.modules["aibot"] = _aibot

import dingtalk_stream_server as DS  # noqa: E402
import receive as R  # noqa: E402
import wecom_aibot_server as WS  # noqa: E402
import wecom_webhook as WW  # noqa: E402
from wecom_webhook import WeComCrypto  # noqa: E402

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


print("== 路由与统一入口基础行为 ==")
check("路径归一化", R.normalize_path("lark/") == "/lark"
      and R.normalize_path("/") == "/", R.normalize_path("lark/"))
check("默认路由覆盖四渠道", R.parse_routes("") == {
    "/lark": "feishu", "/dingtalk": "dingtalk",
    "/wecom": "wecom", "/wechat": "wechat-service"})
check("自定义路由可用等号分隔",
      R.parse_routes("lark=feishu, /dingtalk=dingtalk") == {
          "/lark": "feishu", "/dingtalk": "dingtalk"})
_saved_feishu_mode = os.environ.pop("FEISHU_MODE", None)
# receive 的 _env 在环境变量为空时会回退读 ENV_PATH，这里指到临时空文件，
# 免得本机 /etc/nopass-agent/env 里已有的 FEISHU_MODE 让断言失真。
_saved_env_path = R.ENV_PATH
_empty_env = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
_empty_env.close()
R.ENV_PATH = _empty_env.name
try:
    check("未声明 FEISHU_MODE 不注册 /lark",
          not R.connector_http_enabled("feishu"))
    os.environ["FEISHU_MODE"] = "webhook"
    check("显式声明 webhook 才注册 /lark", R.connector_http_enabled("feishu"))
    os.environ["FEISHU_MODE"] = "wbesocket"
    check("取值无法识别也不注册 /lark", not R.connector_http_enabled("feishu"))
finally:
    R.ENV_PATH = _saved_env_path
    os.unlink(_empty_env.name)
    os.environ.pop("FEISHU_MODE", None)
    if _saved_feishu_mode is not None:
        os.environ["FEISHU_MODE"] = _saved_feishu_mode


class _Names:
    def __init__(self, names):
        self._names = names

    def names(self):
        return list(self._names)


filtered = R.filter_routes(
    {"/lark": "feishu", "/dingtalk": "dingtalk"}, _Names(["feishu"]))
check("只保留已安装连接器的路由", filtered == {"/lark": "feishu"}, filtered)


# 假上游：原样记录公共入口转来的路径、查询串、请求体和自定义头
upstream_seen = []


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _do(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        upstream_seen.append({
            "method": self.command,
            "path": self.path,
            "x_test": self.headers.get("X-Test", ""),
            "body": body.decode("utf-8"),
        })
        data = json.dumps({"seen": upstream_seen[-1]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = _do
    do_POST = _do


upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
upstream_port = upstream.server_address[1]
threading.Thread(target=upstream.serve_forever, daemon=True).start()

manager = R.LocalConnectorManager({"feishu": ("127.0.0.1", upstream_port)})
received_events = []
server = R.make_server(
    ("127.0.0.1", 0), manager, lambda c, e: received_events.append((c, e)),
    {"/lark": "feishu"},
)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()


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
    health = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/health/", timeout=3).read()
    check("健康检查带尾斜杠可用", health == b"ok", health)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/lark/?x=1&x=2&empty=",
        data=b'{"a":1}', method="POST", headers={"X-Test": "yes"})
    body = json.loads(urllib.request.urlopen(req, timeout=3).read())
    seen = upstream_seen[-1]
    check("公共入口把路径/查询串/请求体转给连接器",
          seen["method"] == "POST" and seen["path"].startswith("/lark?")
          and "x=1" in seen["path"] and "empty=" in seen["path"]
          and seen["body"] == '{"a":1}' and seen["x_test"] == "yes",
          (seen, body))
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/none",
                                   method="GET"), timeout=3)
        missing_status = 200
    except urllib.error.HTTPError as exc:
        missing_status = exc.code
    check("未知路径返回 404", missing_status == 404, missing_status)
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/lark",
                                   method="PUT"), timeout=3)
        put_status = 200
    except urllib.error.HTTPError as exc:
        put_status = exc.code
    check("不支持的方法返回 405", put_status == 405, put_status)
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
    upstream.shutdown()
    upstream.server_close()

print("== 钉钉 HTTP 回调 ==")
os.environ["DINGTALK_CLIENT_ID"] = "ding_test"
os.environ["DINGTALK_CLIENT_SECRET"] = "ding_sec"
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
ding_sign = DW.sign(ts, "ding_sec")
resp = DW.verify_inbound({
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": ding_sign},
    "body_b64": base64.b64encode(ding_body).decode(),
})
check("钉钉回调验签并归一化单聊事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["sender"] == "corp1:staff1"
      and resp["events"][0]["chat_id"] == "staff1"
      and resp["events"][0]["text"] == "钉钉你好"
      and json.loads(resp["body"])["success"] is True, resp)
old_sign = base64.b64encode(__import__("hmac").new(
    b"ding_sec", f"{ts}\n".encode(), __import__("hashlib").sha256
).digest()).decode()
resp = DW.verify_inbound({
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": old_sign},
    "body_b64": base64.b64encode(ding_body).decode(),
})
check("钉钉旧错误签名被拒", resp["status"] == 403, resp)
resp = DW.verify_inbound({
    "method": "GET", "path": "/dingtalk", "query": {},
    "headers": {}, "body_b64": "",
})
check("钉钉 GET 探活返回 200", resp["status"] == 200, resp)

ding_events = []
ding_server = DS.make_webhook_server("127.0.0.1", 0, ding_events.append)
ding_port = ding_server.server_address[1]
threading.Thread(target=ding_server.serve_forever, daemon=True).start()
try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{ding_port}/dingtalk", data=ding_body, method="POST",
        headers={"timestamp": ts, "sign": ding_sign,
                 "Content-Type": "application/json"})
    body = json.loads(urllib.request.urlopen(req, timeout=3).read())
    for _ in range(30):
        if ding_events:
            break
        time.sleep(0.02)
    check("钉钉本地 HTTP 入口 ACK 并派发事件",
          body == {"success": True} and len(ding_events) == 1
          and ding_events[0]["text"] == "钉钉你好", (body, ding_events))
finally:
    ding_server.shutdown()
    ding_server.server_close()

print("== 企业微信 HTTP 回调 ==")
AES_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode().rstrip("=")
os.environ["WECOM_BOT_TOKEN"] = "wctok"
os.environ["WECOM_BOT_ENCODING_AES_KEY"] = AES_KEY
os.environ["WECHAT_BOT_ID"] = "bot_wc"
tmp_dir = tempfile.mkdtemp()
wccrypt = WeComCrypto("wctok", AES_KEY)
wc_echo = wccrypt.encrypt("hello")
wc_ts, wc_nonce = "1700000000", "wcnonce"
wc_sig = wccrypt.signature(wc_ts, wc_nonce, wc_echo)
resp = WW.verify_inbound({
    "method": "GET", "path": "/wecom",
    "query": {"msg_signature": [wc_sig], "timestamp": [wc_ts],
              "nonce": [wc_nonce], "echostr": [wc_echo]},
    "headers": {}, "body_b64": "",
})
check("企微 GET 回调验签解密", resp["status"] == 200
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
wc_sig = wccrypt.signature(wc_ts, wc_nonce, wc_enc)
resp = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [wc_sig], "timestamp": [wc_ts],
              "nonce": [wc_nonce]},
    "headers": {},
    "body_b64": base64.b64encode(
        json.dumps({"encrypt": wc_enc}).encode()).decode(),
})
check("企微 POST 解密并归一化事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["sender"] == "u1"
      and resp["events"][0]["chat_id"] == "c1"
      and resp["events"][0]["text"] == "企微你好"
      and resp["events"][0]["response_url"]
      == "https://example.invalid/response", resp)
ack = json.loads(resp["body"])
check("企微 ACK 是加密响应",
      "encrypt" in ack and "msgsignature" in ack
      and wccrypt.decrypt(ack["encrypt"]) == "success", ack)
check("企微事件携带 response_url",
      resp["events"][0]["response_url"] == "https://example.invalid/response",
      resp["events"][0])

# adapter 进程内保存 response_url 并通过它发 markdown；只替换 requests.post
class _FakeResp:
    status_code = 200

    def json(self):
        return {"errcode": 0}


captured = {}


def _fake_post(url, **kwargs):
    captured["url"] = url
    captured.update(kwargs)
    return _FakeResp()


orig_post = WS.requests.post
WS.requests.post = _fake_post
try:
    ok_url = WS.send_text(
        "c1", "回复文本",
        response_url=resp["events"][0]["response_url"])
finally:
    WS.requests.post = orig_post
check("企微 adapter 只用本条 response_url 发 markdown，不经过 deliver",
      ok_url is True and captured.get("url") == "https://example.invalid/response"
      and captured.get("json") == {
          "msgtype": "markdown", "markdown": {"content": "回复文本"}},
      (ok_url, captured))

# deliver 只走企微 adapter 本机端点，由 adapter 决定 response_url 还是长连接
sock_path = os.path.join(tmp_dir, "wecom.sock")
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(1)
deliver_seen = {}


def _serve_deliver():
    conn, _ = srv.accept()
    data = b""
    while not data.endswith(b"\n"):
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    deliver_seen.update(json.loads(data.decode()))
    conn.sendall(b'{"ok": true}\n')
    conn.close()


threading.Thread(target=_serve_deliver, daemon=True).start()
orig_sock = D.WECOM_SOCK
D.WECOM_SOCK = sock_path
try:
    ok_send, detail = D.deliver("企业微信", "c1", "回复文本")
finally:
    D.WECOM_SOCK = orig_sock
    srv.close()
check("deliver 企微统一交给 adapter 本机端点",
      ok_send is True and deliver_seen == {
          "chatid": "c1", "text": "回复文本"},
      (ok_send, detail, deliver_seen))


print("== 打包清单 ==")
import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "build_debs", os.path.join(os.path.dirname(HERE), "packaging", "build_debs.py"))
bd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bd)
core = next(j for j in bd.JOBS if j["name"] == "python3-nopass-agent")
check("主包含 receive.py 与 receive unit，且不含已删除的 response_url 缓存模块",
      "receive.py" in core["files"]
      and "wecom_response_urls.py" not in core["files"]
      and "nopass-agent-receive.service" in core["units"], core)
check("钉钉包含 webhook 与 crypto 模块；企微包含 webhook 与卡片模块",
      all(f in next(
          j for j in bd.JOBS
          if j["name"] == "python3-nopass-agent-connector-dingtalk")["files"]
          for f in ("dingtalk_webhook.py", "dingtalk_crypto.py"))
      and next(
          j for j in bd.JOBS
          if j["name"] == "python3-nopass-agent-connector-wecom")["files"]
      == ["wecom_aibot_server.py", "wecom_card.py", "wecom_webhook.py"])

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)