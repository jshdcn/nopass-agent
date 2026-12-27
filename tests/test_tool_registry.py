"""动态工具注册表离线回归：声明校验、过滤、冲突隔离与编排层调用。"""
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "tool_registry.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    _stub.load_profile_config = lambda *_a, **_k: {}
    _stub.profile_allows_shell = lambda cfg: str(
        (cfg or {}).get("AGENT_ALLOW_SHELL") or "").strip().lower() in (
            "1", "true", "yes", "on")
    sys.modules["config"] = _stub

import nopass_agent as PA
import orchestrator as O
import tool_registry as TR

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


def spec(name, description="test tool"):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    }


print("== 注册与过滤 ==")
reg = TR.ToolRegistry()
reg.register(spec("alpha"), handler=lambda args, ctx: "a:" + args["text"])
reg.register(spec("beta"), handler=lambda args, ctx: "b:" + args["text"])
check("注册后可查找", reg.get("alpha") is not None and reg.names() == ["alpha", "beta"],
      reg.names())
check("specs按名称过滤", [s["function"]["name"] for s in reg.specs({"BETA"})] == ["beta"])
check("空过滤返回空", reg.specs(set()) == [])
check("parse_names支持逗号空格", reg.parse_names("probe, PROPOSE\nfoo") == {
    "probe", "propose", "foo"})
check("调用handler返回文本", reg.call("alpha", {"text": "x"}, {}) == (True, "a:x"))
check("未知工具返回错误", reg.call("missing", {}, {})[0] is False)
check("handler异常收敛为失败",
      reg.call("alpha", {"text": "x"}, None)[0] is True and
      reg.register(spec("boom"), handler=lambda a, c: 1 / 0) is not None and
      reg.call("boom", {}, {})[0] is False)
check("无handler工具返回未实现",
      (lambda r: r[0] is False and "未实现" in r[1])(reg.call("nohandler", {}, {}))
      if reg.register(spec("nohandler")) else False)

print("== 冲突与批量隔离 ==")
try:
    reg.register(spec("alpha"))
    check("同名默认拒绝", False)
except TR.ToolRegistrationError as exc:
    check("同名默认拒绝", "重复" in str(exc), str(exc))
reg.register(spec("alpha", "replacement"), replace=True)
check("replace可替换", reg.get("alpha").spec["function"]["description"] == "replacement")
registered, failures = reg.register_many([
    spec("gamma"), spec("bad name"), spec("gamma"),
], source="plugin")
check("批量注册隔离坏项", registered == ["gamma"] and len(failures) == 2, (registered, failures))
check("按source批量卸载", sorted(reg.unregister_source("plugin")) == ["gamma"]
      and reg.get("gamma") is None)
for invalid in (None, {}, {"type": "function"},
                {"type": "function", "function": {"name": "bad name",
                                                  "description": "x", "parameters": {}}}):
    try:
        reg.register(invalid)
        check(f"非法spec拒绝 {invalid!r}", False)
    except TR.ToolRegistrationError:
        check(f"非法spec拒绝 {invalid!r}", True)

print("== 与nopass_agent集成 ==")
PA_TOOLS = [t["function"]["name"] for t in PA.TOOLS]
check("内置工具为probe/propose/memory", PA_TOOLS == ["probe", "propose", "memory"], PA_TOOLS)
check("configured_tools仍按AGENT_TOOLS过滤",
      [t["function"]["name"] for t in PA.configured_tools({"AGENT_TOOLS": "PROBE"})] == ["probe"]
      and PA.configured_tools({"AGENT_TOOLS": ""}) == [])

print("== 编排层动态工具调用 ==")
O._STORE = None
O._EXT = False
O._PENDING.clear()
default = TR.default_registry()
default.register(spec("echo_tool"), handler=lambda args, ctx: "echo:" + str(args.get("text", "")),
                 source="test")
try:
    state = {"step": 0}

    def fake_chat(messages, cfg, mock, allow_tools=True):
        state["step"] += 1
        if state["step"] == 1:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "echo_tool",
                                 "arguments": json.dumps({"text": "hi"})},
                }],
            }
        return {"role": "assistant", "content": "done"}

    O.chat = fake_chat
    ctx = {"cfg": {"AGENT_TOOLS": "echo_tool"}, "mock": True,
           "channel": "飞书", "chat_id": "oc_dynamic", "sender": "u1"}
    actions = O.respond("call echo", ctx)
    hist = O.store().history("飞书:oc_dynamic")
    tool_results = [m.get("content") for m in hist if m.get("role") == "tool"]
    check("动态工具进入工具表并被调用",
          actions == [{"type": "text", "text": "done"}]
          and tool_results == ["echo:hi"], (actions, hist))
finally:
    default.unregister("echo_tool")

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    for item in bad:
        print("FAIL:", item)
    sys.exit(1)