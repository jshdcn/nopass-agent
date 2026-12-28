"""R6插件运行态回归：目录发现、技能索引、MCP工具、主流程注入与关闭清理。"""
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "plugin_runtime.py")):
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
    _stub.profile_allows_shell = lambda cfg: False
    sys.modules["config"] = _stub

import agent_plugins as AP
import nopass_agent as PA
import orchestrator as OR
import plugin_runtime as PR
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


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


STDIO_SERVER = r'''
import json, sys
PROTO = "2026-07-28"

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def reply(mid, result):
    send({"jsonrpc": "2.0", "id": mid, "result": result})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    if mid is None:
        continue
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "server/discover":
        reply(mid, {"resultType": "complete", "supportedVersions": [PROTO],
                    "capabilities": {"tools": {}}, "_meta": {}})
    elif method == "tools/list":
        reply(mid, {"resultType": "complete", "tools": [
            {"name": "echo", "description": "echo",
             "inputSchema": {"type": "object",
                             "properties": {"text": {"type": "string"}}}}]})
    elif method == "tools/call":
        args = params.get("arguments") or {}
        reply(mid, {"resultType": "complete",
                    "content": [{"type": "text",
                                 "text": "echo:" + str(args.get("text", ""))}]})
    else:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "not found"}})
'''

tmp = tempfile.mkdtemp(prefix="plugin-runtime-test-")
plugins_dir = os.path.join(tmp, "plugins")
data_dir = os.path.join(tmp, "data")
alpha = os.path.join(plugins_dir, "alpha")
write(os.path.join(alpha, "plugin.json"), json.dumps({
    "$schema": AP.PLUGIN_SCHEMA,
    "name": "alpha", "version": "1.0.0", "description": "alpha plugin",
}))
write(os.path.join(alpha, "skills", "summarize", "SKILL.md"),
      "---\nname: summarize\ndescription: 总结文本\n---\n\n# 总结\nSECRET_BODY\n")
server_path = os.path.join(alpha, "server")
write(server_path, "#!/usr/bin/env python3\n" + STDIO_SERVER)
os.chmod(server_path, 0o755)
write(os.path.join(alpha, "mcp.json"), json.dumps({
    "$schema": AP.MCP_SCHEMA,
    "mcpServers": {"local": {
        "type": "stdio", "command": "./server",
        "env": {"ALPHA_DATA": "${PLUGIN_DATA}"},
    }},
}))
beta = os.path.join(plugins_dir, "beta")
write(os.path.join(beta, "plugin.json"), json.dumps({
    "$schema": AP.PLUGIN_SCHEMA,
    "name": "beta", "version": "1.0.0",
}))
write(os.path.join(beta, "skills", "notes", "SKILL.md"),
      "---\nname: notes\ndescription: 记笔记\n---\n\n# Notes\nBETA_BODY\n")
write(os.path.join(plugins_dir, "broken", "plugin.json"), "{bad json")

print("== 插件发现与组件挂载 ==")
registry = TR.ToolRegistry()
for spec in TR.BUILTIN_TOOLS:
    registry.register(spec, source="builtin")
runtime = PR.PluginRuntime(plugin_dir=plugins_dir, data_root=data_dir,
                           registry=registry, timeout=5).load()
check("加载合法插件", set(runtime.plugins) == {"alpha", "beta"}, runtime.plugins)
check("坏插件隔离为failure", len(runtime.failures) == 1 and
      runtime.failures[0][0].endswith("broken"), runtime.failures)
check("PLUGIN_DATA目录已创建",
      os.path.isdir(os.path.join(data_dir, "alpha")), runtime.issues)
prompt = runtime.skill_prompt({"AGENT_PLUGINS": "*"})
check("技能索引包含两个插件技能",
      "## 可用技能" in prompt and "summarize" in prompt and "notes" in prompt,
      prompt)
check("技能索引不含SKILL.md正文",
      "SECRET_BODY" not in prompt and "BETA_BODY" not in prompt)
check("注册use_skill", registry.get("use_skill") is not None)
check("MCP工具已按插件前缀注册",
      registry.get("alpha__local__echo") is not None, registry.names())
check("plugin工具名集合完整",
      set(runtime.tool_names({"AGENT_PLUGINS": "*"})) ==
      {"use_skill", "alpha__local__echo"},
      runtime.tool_names({"AGENT_PLUGINS": "*"}))
check("AGENT_PLUGINS默认空不启用任何插件",
      runtime.skill_prompt({}) == "" and runtime.tool_names({}) == [] and
      runtime.tool_names({"AGENT_PLUGINS": ""}) == [] and
      runtime.tool_names({"AGENT_PLUGINS": ", "}) == [] and
      runtime.skill_prompt({"AGENT_PLUGINS": "*"}) != "",
      (runtime.skill_prompt({}), runtime.tool_names({})))

print("== 工具调用 ==")
ok_skill, skill_text = registry.call(
    "use_skill", {"name": "summarize"}, {"cfg": {"AGENT_PLUGINS": "*"}})
check("use_skill加载完整技能",
      ok_skill and "SECRET_BODY" in skill_text, skill_text)
ok_mcp, mcp_text = registry.call("alpha__local__echo", {"text": "hi"})
check("MCP工具可被注册表调用", ok_mcp and mcp_text == "echo:hi", mcp_text)

print("== R7 profile插件权限与子进程环境 ==")
alpha_prompt = runtime.skill_prompt({"AGENT_PLUGINS": "alpha"})
check("AGENT_PLUGINS过滤技能索引",
      "summarize" in alpha_prompt and "notes" not in alpha_prompt,
      alpha_prompt)
check("AGENT_PLUGINS过滤MCP工具",
      set(runtime.tool_names({"AGENT_PLUGINS": "beta"})) == {"use_skill"}
      and set(runtime.tool_names({"AGENT_PLUGINS": "alpha"})) ==
      {"use_skill", "alpha__local__echo"}, runtime.tool_names({"AGENT_PLUGINS": "beta"}))
check("AGENT_PLUGINS=none时无插件工具",
      runtime.tool_names({"AGENT_PLUGINS": "none"}) == [],
      runtime.tool_names({"AGENT_PLUGINS": "none"}))
check("未配置AGENT_PLUGINS时use_skill拒绝激活",
      not registry.call(
          "use_skill", {"name": "summarize"}, {"cfg": {}})[0],
      registry.call("use_skill", {"name": "summarize"}, {"cfg": {}}))
ok_deny, deny_text = registry.call(
    "use_skill", {"name": "notes"}, {"cfg": {"AGENT_PLUGINS": "alpha"}})
check("未启用插件的技能不可激活",
      not ok_deny and "未启用" in deny_text, deny_text)
old_secret = os.environ.get("AI_API_KEY")
os.environ["AI_API_KEY"] = "must-not-leak"
try:
    clean_env = AP.plugin_subprocess_env(
        os.path.join(plugins_dir, "alpha"), os.path.join(data_dir, "alpha"))
finally:
    if old_secret is None:
        os.environ.pop("AI_API_KEY", None)
    else:
        os.environ["AI_API_KEY"] = old_secret
check("MCP子进程环境不继承凭据", "AI_API_KEY" not in clean_env, clean_env)
check("MCP子进程HOME/TMP指向PLUGIN_DATA",
      clean_env.get("HOME") == os.path.join(data_dir, "alpha")
      and clean_env.get("TMPDIR") == os.path.join(data_dir, "alpha"),
      clean_env)
check("PLUGIN_DATA目录权限为0700",
      (os.stat(os.path.join(data_dir, "alpha")).st_mode & 0o777) == 0o700)

print("== 主流程注入与关闭清理 ==")
PR.close_plugin_runtime()
global_rt = PR.initialize_plugin_runtime(
    plugin_dir=plugins_dir, data_root=data_dir, timeout=5)
default_tools = [s["function"]["name"] for s in PA.configured_tools({})]
check("默认空AGENT_PLUGINS不注入任何插件工具", default_tools == [],
      default_tools)
default_prompt = OR._system_prompt("test:local", {"cfg": {}})
check("默认空AGENT_PLUGINS不注入技能索引",
      "summarize" not in default_prompt and "notes" not in default_prompt,
      default_prompt[-300:])
tool_names = [s["function"]["name"]
              for s in PA.configured_tools({"AGENT_PLUGINS": "*"})]
check("空AGENT_TOOLS在*下仍启用插件工具",
      "use_skill" in tool_names and "alpha__local__echo" in tool_names,
      tool_names)
system_prompt = OR._system_prompt("test:local", {"cfg": {"AGENT_PLUGINS": "*"}})
check("system prompt注入技能索引", "summarize" in system_prompt and
      "notes" in system_prompt, system_prompt[-300:])
check("system prompt含工具与轮次说明",
      "最多6轮" in system_prompt, system_prompt[:300])
check("system prompt不泄漏技能正文", "SECRET_BODY" not in system_prompt)
beta_tools = [s["function"]["name"] for s in
              PA.configured_tools({"AGENT_PLUGINS": "beta"})]
check("主流程按profile隐藏MCP工具", beta_tools == ["use_skill"], beta_tools)
beta_prompt = OR._system_prompt("test:local", {"cfg": {"AGENT_PLUGINS": "beta"}})
check("主流程按profile隐藏其他插件技能",
      "notes" in beta_prompt and "summarize" not in beta_prompt,
      beta_prompt[-300:])
status_lines = global_rt.describe_status({"AGENT_PLUGINS": "alpha"})
local_status = runtime.describe_status()
check("status显示坏插件加载失败",
      any("插件加载失败" in line and "broken" in line for line in local_status),
      local_status)
check("status反映插件与profile启用状态",
      any("alpha 1.0.0" in line for line in status_lines) and
      any("beta 1.0.0" in line and "未启用" in line for line in status_lines),
      status_lines)

global_rt.close()
PR.close_plugin_runtime()
check("关闭后use_skill已卸载",
      TR.default_registry().get("use_skill") is None)
check("关闭后MCP工具已卸载",
      TR.default_registry().get("alpha__local__echo") is None,
      TR.default_registry().names())
check("关闭后configured_tools回到空",
      PA.configured_tools({}) == [], PA.configured_tools({}))

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("FAIL: " + ", ".join(bad))
    sys.exit(1)
