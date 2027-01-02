"""0.3.1 回归：MODE=webhook 时连接器不常驻，宿主进程内验签并派发事件。

覆盖四层：
1. 取值归一：实例级 MODE 的识别集合与连接器一致；
2. 分流：webhook 进进程内、both/长连接仍转发、无 MODE 渠道行为不变；
3. 端到端：宿主 HTTP 入口不经过任何连接器端口也能 ACK 回调并派发事件；
4. 打包：三个连接器 unit 带 ExecCondition，receive 与微信服务号不带。
"""
import base64
import importlib
import json
import os
import sys
import threading
import types
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "receive.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
ROOT = os.path.dirname(HERE)
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(ROOT, "packaging"))

import receive as R  # noqa: E402
import webhook_adapter as A  # noqa: E402

_FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        _FAILS.append(name)


def set_modes(**pairs):
    for key, value in pairs.items():
        os.environ[key] = value


def clear_modes(*keys):
    for key in keys:
        os.environ.pop(key, None)


def challenge_request(text="abc123"):
    raw = json.dumps({"type": "url_verification", "challenge": text}).encode("utf-8")
    return {
        "method": "POST",
        "path": "/lark",
        "query": {},
        "headers": {},
        "body_b64": base64.b64encode(raw).decode("ascii"),
    }


def http_post(port, path, payload):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=payload, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read().decode("utf-8")


print("== 取值归一 ==")
check("webhook 与别名归一到 webhook",
      [A.resolve_mode(v) for v in ("webhook", "callback", "回调")] == ["webhook"] * 3)
check("长连接取值归一到 long",
      [A.resolve_mode(v) for v in ("ws", "stream", "长连接")] == ["long"] * 3)
check("both 与别名归一到 both",
      [A.resolve_mode(v) for v in ("both", "双模式")] == ["both"] * 2)
check("空值与非法值返回空串",
      A.resolve_mode("") == "" and A.resolve_mode("foo") == "" and A.resolve_mode(None) == "")

print("== 渠道分流 ==")
clear_modes("FEISHU_MODE", "DINGTALK_MODE", "WECOM_MODE")
set_modes(FEISHU_MODE="webhook", DINGTALK_MODE="both", WECOM_MODE="ws")
check("webhook 渠道进程内接手", A.inline_enabled("feishu") is True)
check("both 渠道不进程内接手", A.inline_enabled("dingtalk") is False)
check("长连接渠道不进程内接手", A.inline_enabled("wecom") is False)
check("无 MODE 渠道不进进程内", A.inline_enabled("wechat-service") is False)
upstreams, inline = R.build_targets()
check("webhook 渠道不占本机转发端口", "feishu" not in upstreams,
      f"upstreams={sorted(upstreams)}")
check("both 渠道仍转发给常驻进程", "dingtalk" in upstreams,
      f"upstreams={sorted(upstreams)}")
check("无 MODE 渠道仍转发", "wechat-service" in upstreams,
      f"upstreams={sorted(upstreams)}")
check("长连接渠道不开回调端口", "wecom" not in upstreams,
      f"upstreams={sorted(upstreams)}")
check("进程内集合只有 webhook 渠道", inline == {"feishu"}, f"inline={inline}")

manager = R.HybridManager(upstreams, inline)
check("HybridManager 汇总渠道", manager.names() == ["dingtalk", "feishu", "wechat-service"],
      manager.names())
check("分流结果可查询", manager.target_of("feishu") == "inline"
      and manager.target_of("dingtalk") == "forward")

print("== 进程内验签不碰连接器端口 ==")
# 把 feishu 的转发地址指到一个不可能连通的端口：若仍走转发会直接抛连接错误。
probe = R.HybridManager({"feishu": ("127.0.0.1", 1)}, {"feishu"})
result = probe.verify_inbound("feishu", challenge_request())
check("进程内验签返回挑战应答", result.get("status") == 200, result)
check("挑战值原样返回", json.loads(result.get("body") or "{}").get("challenge") == "abc123",
      result.get("body"))

print("== 宿主 HTTP 入口端到端 ==")
server = R.make_server(("127.0.0.1", 0), probe, probe.dispatch, {"/lark": "feishu"})
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    status, body = http_post(port, "/lark",
                             json.dumps({"type": "url_verification",
                                         "challenge": "e2e"}).encode("utf-8"))
    check("宿主直接 ACK 回调", status == 200, status)
    check("宿主回传 challenge", json.loads(body).get("challenge") == "e2e", body)
finally:
    server.shutdown()

print("== 事件派发走渠道业务处理 ==")
seen = []
fake = types.ModuleType("feishu_ws_server")
fake.cfg = {}
fake.agent_name = ""
fake._process_http_event = lambda event: seen.append(event)
sys.modules["feishu_ws_server"] = fake
dispatching = R.HybridManager({}, {"feishu"})
dispatching.dispatch("feishu", {"kind": "message", "bot_id": "cli_probe"})
check("事件交回渠道处理", seen == [{"kind": "message", "bot_id": "cli_probe"}], seen)
check("首次处理补齐渠道配置", bool(fake.cfg))
forward_only = R.HybridManager({"dingtalk": ("127.0.0.1", 1)}, set())
before = len(seen)
forward_only.dispatch("feishu", {"kind": "message"})
check("转发渠道不在宿主重复派发", len(seen) == before)
del sys.modules["feishu_ws_server"]

print("== systemd 条件 ==")
gate = importlib.import_module("connector_gate")
os.environ["FEISHU_MODE"] = "webhook"
check("webhook 返回 1 让 unit 跳过", gate.main(["feishu"]) == 1)
os.environ["FEISHU_MODE"] = "ws"
check("长连接返回 0 正常启动", gate.main(["feishu"]) == 0)
os.environ["FEISHU_MODE"] = "both"
check("both 返回 0 正常启动", gate.main(["feishu"]) == 0)
os.environ["FEISHU_MODE"] = "无法识别"
check("非法取值放行交给连接器自己报错", gate.main(["feishu"]) == 0)
check("未知渠道返回 255", gate.main(["slack"]) == 255)
check("缺少渠道参数返回 255", gate.main([]) == 255)
os.environ["FEISHU_MODE"] = "webhook"

print("== 打包清单 ==")
build_debs = importlib.import_module("build_debs")
check("BASE_VER 为 0.3.1", build_debs.BASE_VER == "0.3.1", build_debs.BASE_VER)
units = {}
for job in build_debs.JOBS:
    units.update(job.get("units") or {})
gate_units = {name: text for name, text in units.items() if "ExecCondition" in text}
check("三个连接器 unit 带条件", sorted(gate_units) == [
    "nopass-agent-dingtalk.service", "nopass-agent-feishu.service",
    "nopass-agent.service"], sorted(gate_units))
check("条件指向 connector_gate 与对应渠道",
      all("connector_gate.py " + channel in text
          for text, channel in (
              (gate_units.get("nopass-agent-feishu.service", ""), "feishu"),
              (gate_units.get("nopass-agent-dingtalk.service", ""), "dingtalk"),
              (gate_units.get("nopass-agent.service", ""), "wecom"))))
check("receive unit 不带条件", "ExecCondition" not in units.get("nopass-agent-receive.service", "x"))
check("微信服务号 unit 不带条件",
      "ExecCondition" not in units.get("nopass-agent-wechat-service.service", "x"))
core_files = build_debs.JOBS[0]["files"]
check("主包含新模块", "webhook_adapter.py" in core_files and "connector_gate.py" in core_files,
      core_files)

clear_modes("FEISHU_MODE", "DINGTALK_MODE", "WECOM_MODE")

print()
if _FAILS:
    print(f"失败 {len(_FAILS)} 项：{_FAILS}")
    sys.exit(1)
print("全部通过")
