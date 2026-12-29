"""两层架构回归：连接器插件仅宿主可调用，统一 HTTP 入站按路由 ACK。"""
import base64
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(ROOT, "connectors", "feishu"))

from connector_runtime import ConnectorManager  # noqa: E402
from plugin_runtime import PluginRuntime  # noqa: E402
from receive import make_server  # noqa: E402
import protocol as FP  # noqa: E402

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


print("== 插件分类 ==")
runtime = PluginRuntime(
    plugin_dir=os.path.join(ROOT, "connectors"),
    data_root=tempfile.mkdtemp(),
).load()
check("连接器插件不进入普通插件表", runtime.plugins == {}, list(runtime.plugins))
check("四个连接器插件全部识别", sorted(runtime.connectors) == [
    "dingtalk", "feishu", "wechat-service", "wecom"], list(runtime.connectors))
check("连接器插件不暴露给模型", runtime.tool_names() == [], runtime.tool_names())
runtime.close()

print("== 连接器按次调用（MCP stdio） ==")
cfg_dir = tempfile.mkdtemp()
feishu_cfg = os.path.join(cfg_dir, "feishu")
os.makedirs(feishu_cfg)
with open(os.path.join(feishu_cfg, "env"), "w", encoding="utf-8") as fh:
    fh.write("FEISHU_APP_ID=cli_test\nFEISHU_APP_SECRET=sec\n"
             "FEISHU_ENCRYPT_KEY=enc-key\nFEISHU_VERIFICATION_TOKEN=tk\n")
manager = ConnectorManager(
    plugin_dir=os.path.join(ROOT, "connectors"),
    data_root=tempfile.mkdtemp(), config_dir=cfg_dir,
)
url_payload = json.dumps({"type": "url_verification", "challenge": "ch-1", "token": "tk"})
resp = manager.verify_inbound("feishu", {
    "method": "POST", "path": "/lark",
    "query": {}, "headers": {},
    "body_b64": base64.b64encode(url_payload.encode()).decode(),
})
check("URL 验证由插件解密并返回 challenge",
      json.loads(resp["body"]).get("challenge") == "ch-1" and not resp["events"], resp)

msg_payload = {
    "header": {"event_type": "im.message.receive_v1", "token": "tk"},
    "event": {
        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
        "message": {
            "message_id": "om_1", "chat_id": "oc_1",
            "message_type": "text",
            "content": json.dumps({"text": "你好"}),
        },
    },
}
msg_raw = json.dumps(msg_payload, ensure_ascii=False).encode()
sig = FP.compute_signature("1700000000", "nonce", "enc-key", msg_raw)
resp = manager.verify_inbound("feishu", {
    "method": "POST", "path": "/lark",
    "query": {},
    "headers": {
        "x-lark-request-timestamp": "1700000000",
        "x-lark-request-nonce": "nonce",
        "x-lark-signature": sig,
    },
    "body_b64": base64.b64encode(msg_raw).decode(),
})
check("有效签名消息归一化为宿主事件",
      resp["status"] == 200 and len(resp["events"]) == 1
      and resp["events"][0]["text"] == "你好"
      and resp["events"][0]["confirm_supported"] is True, resp)
bad_resp = manager.verify_inbound("feishu", {
    "method": "POST", "path": "/lark",
    "query": {}, "headers": {"x-lark-signature": "bad"},
    "body_b64": base64.b64encode(msg_raw).decode(),
})
check("错误签名被拒", bad_resp["status"] == 403, bad_resp)
send_resp = manager.send("feishu", {"kind": "text", "chat_id": ""})
check("send 由插件执行并返回统一结果",
      send_resp["ok"] is False and "chat_id" in send_resp["detail"], send_resp)

print("== 宿主统一 HTTP 入站 ==")
received = []


class FakeManager:
    def verify_inbound(self, connector, request):
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"connector": connector, "method": request["method"]}),
            "events": [{"kind": "message", "text": "from-plugin"}],
        }


server = make_server(("127.0.0.1", 0), FakeManager(),
                     lambda connector, event: received.append((connector, event)),
                     {"/lark": "feishu"})
port = server.server_address[1]
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    health = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3).read()
    check("健康检查", health == b"ok", health)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/lark", data=b'{"encrypt":"x"}',
        headers={"Content-Type": "application/json"}, method="POST")
    body = urllib.request.urlopen(req, timeout=3).read()
    check("路径路由到连接器并立即返回插件ACK",
          json.loads(body).get("connector") == "feishu", body)
    check("事件交给宿主 dispatcher", received == [("feishu", {"kind": "message", "text": "from-plugin"})], received)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/none", timeout=3)
        missing_status = 200
    except urllib.error.HTTPError as exc:
        missing_status = exc.code
    check("未知路径返回 404", missing_status == 404, missing_status)
finally:
    server.shutdown()
    server.server_close()

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)