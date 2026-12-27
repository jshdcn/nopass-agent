"""Agent Plugins 1.1加载器离线回归：manifest、路径安全、组件发现与隔离。"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "agent_plugins.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import agent_plugins as AP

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


TMP = tempfile.mkdtemp(prefix="nopass-plugins-")


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def manifest(name="demo", **extra):
    data = {
        "$schema": AP.PLUGIN_SCHEMA,
        "name": name,
        "version": "1.0.0",
        "description": "demo plugin",
    }
    data.update(extra)
    return data


def make_plugin(dirname, mf=None, skills=None, mcp=None, hooks=None):
    root = os.path.join(TMP, dirname)
    os.makedirs(root, exist_ok=True)
    write(os.path.join(root, "plugin.json"),
          json.dumps(mf if mf is not None else manifest(dirname), ensure_ascii=False))
    for name, text in (skills or {}).items():
        write(os.path.join(root, "skills", name, "SKILL.md"), text)
    if mcp is not None:
        write(os.path.join(root, "mcp.json"),
              mcp if isinstance(mcp, str) else json.dumps(mcp, ensure_ascii=False))
    if hooks is not None:
        write(os.path.join(root, "hooks.json"),
              hooks if isinstance(hooks, str) else json.dumps(hooks, ensure_ascii=False))
    return root


def skill_md(name):
    return f"---\nname: {name}\ndescription: Use this skill for {name}.\n---\n\n# {name}\n"


print("== 完整插件 ==")
root = make_plugin(
    "full-plugin",
    mf=manifest("full-plugin", displayName="Full Plugin",
                author={"name": "Alice"},
                extensions={"com.example.client": {"anything": True}},
                futureField="ignored"),
    skills={"summarize": skill_md("summarize"),
            "bad-skill": "---\nname: Bad\ndescription: x\n---\n"},
    mcp={
        "$schema": AP.MCP_SCHEMA,
        "mcpServers": {
            "local-validator": {
                "type": "stdio",
                "command": "./bin/validator",
                "args": ["--data", "${PLUGIN_DATA}/validator"],
                "env": {"CONFIG": "${PLUGIN_ROOT}/config.json"},
                "cwd": "${PLUGIN_ROOT}",
            },
            "deployment-api": {
                "type": "streamable-http",
                "url": "https://deploy.example.com/mcp",
                "headers": {"X-Tenant": "public-tenant"},
            },
            "legacy-events": {
                "type": "sse",
                "url": "http://127.0.0.1:9000/sse",
            },
            "bad-path": {
                "type": "stdio",
                "command": "../bin/validator",
            },
        },
    },
    hooks={
        "$schema": AP.HOOKS_SCHEMA,
        "hooks": {
            "SessionStart": [{"command": "./hooks/load", "args": ["${PLUGIN_ROOT}/x"]}],
            "PreToolUse": [
                {"command": "./hooks/check"},
                {"command": "../escape"},
            ],
            "UnknownEvent": [{"command": "./hooks/x"}],
            "Stop": [],
        },
    },
)
p = AP.load_plugin(root, data_root=os.path.join(TMP, "data"))
check("插件名", p.name == "full-plugin" and p.display_name == "Full Plugin", p)
check("未知顶层字段只警告", len(p.warnings) == 1 and "futureField" in p.warnings[0]
      and "futureField" not in p.manifest, p.warnings)
check("有效skill被加载", list(p.skills) == ["summarize"], p.skills)
check("无效skill被跳过", any("bad-skill" in x for x in p.issues), p.issues)
check("有效MCP保留3个", set(p.mcp_servers) == {
    "local-validator", "deployment-api", "legacy-events"}, p.mcp_servers)
check("无效MCP只跳过自身", any("bad-path" in x for x in p.issues), p.issues)
check("hooks有效事件与处理器", list(p.hooks) == ["SessionStart", "PreToolUse"]
      and len(p.hooks["PreToolUse"]) == 1, p.hooks)
check("hooks未知事件被跳过", any("UnknownEvent" in x for x in p.issues), p.issues)
expanded = AP.expanded_mcp_server(
    p.mcp_servers["local-validator"], p.root, p.data_dir)
check("MCP占位符展开",
      expanded["args"][1] == p.data_dir + "/validator"
      and expanded["env"]["CONFIG"] == p.root + "/config.json"
      and expanded["cwd"] == p.root, expanded)
check("MCP相对command解析为插件内绝对路径",
      expanded["command"] == os.path.join(p.root, "bin/validator"), expanded)
no_cwd = dict(p.mcp_servers["local-validator"])
no_cwd.pop("cwd")
expanded_no_cwd = AP.expanded_mcp_server(no_cwd, p.root, p.data_dir)
check("MCP省略cwd默认插件根目录", expanded_no_cwd["cwd"] == p.root,
      expanded_no_cwd)
for raw_cwd, expected_cwd in (
    ("./sub", os.path.join(p.root, "sub")),
    ("${PLUGIN_ROOT}/sub", os.path.join(p.root, "sub")),
    ("${PLUGIN_ROOT}", p.root),
    ("${PLUGIN_DATA}/sub", os.path.join(p.data_dir, "sub")),
    ("${PLUGIN_DATA}", p.data_dir),
):
    cfg = dict(p.mcp_servers["local-validator"])
    cfg["cwd"] = raw_cwd
    got = AP.expanded_mcp_server(cfg, p.root, p.data_dir)["cwd"]
    check(f"MCP cwd解析 {raw_cwd}", got == expected_cwd, got)
for label, cfg in (
    ("command逃逸", {"type": "stdio", "command": "./../escape"}),
    ("cwd逃逸", {"type": "stdio", "command": "python3",
                 "cwd": "${PLUGIN_ROOT}/../escape"}),
):
    try:
        AP.expanded_mcp_server(cfg, p.root, p.data_dir)
        check(label + "被拒绝", False)
    except ValueError:
        check(label + "被拒绝", True)
check("hook args占位符展开",
      AP.expanded_hook_handler(p.hooks["SessionStart"][0], p.root, p.data_dir)["args"][0]
      == p.root + "/x")
env = AP.plugin_subprocess_env(p.root, p.data_dir,
                               configured_env={"X": "1", "PLUGIN_ROOT": "/bad"},
                               base_env={"PATH": "/bin", "PLUGIN_DATA": "/bad"})
check("子进程环境覆盖并保留变量",
      env["X"] == "1" and env["PLUGIN_ROOT"] == p.root
      and env["PLUGIN_DATA"] == p.data_dir and env["PATH"] == "/bin", env)
check("占位符只展开已知变量",
      AP.expand_plugin_vars("${OTHER}/${PLUGIN_ROOT}", "/r", "/d") == "${OTHER}//r")

print("== manifest校验 ==")
mf_errors = []
for label, mf, must in [
    ("缺schema", {"name": "x"}, "schema"),
    ("版本不支持", {"$schema": "https://agent-plugins.org/schemas/9.9.9/plugin.schema.json", "name": "x"}, "不支持"),
    ("大写name", manifest("Bad"), "name"),
    ("连续连字符", manifest("bad--name"), "name"),
    ("尾部点", manifest("bad."), "name"),
    ("author未知字段", manifest("x", author={"name": "a", "x": "b"}), "author"),
    ("keywords类型错", manifest("x", keywords="a"), "keywords"),
    ("extensions值非对象", manifest("x", extensions={"com.example": []}), "extensions"),
]:
    path = make_plugin("bad-" + str(len(mf_errors)), mf=mf)
    try:
        AP.load_plugin(path)
        mf_errors.append(label)
    except AP.PluginLoadError as exc:
        if must not in str(exc):
            mf_errors.append(f"{label}:{exc}")
check("非法manifest全部拒绝", not mf_errors, mf_errors)

print("== 路径与固定位置安全 ==")
outside = os.path.join(TMP, "outside.json")
write(outside, json.dumps(manifest("linked")))
root = os.path.join(TMP, "linked-plugin")
os.makedirs(root)
os.symlink(outside, os.path.join(root, "plugin.json"))
try:
    AP.load_plugin(root)
    check("plugin.json逃逸拒绝", False)
except AP.PluginLoadError as exc:
    check("plugin.json逃逸拒绝", "逃出" in str(exc), str(exc))

root = make_plugin("escape-skill")
os.makedirs(os.path.join(root, "skills", "escape"))
os.symlink(outside, os.path.join(root, "skills", "escape", "SKILL.md"))
p = AP.load_plugin(root)
check("skill文件逃逸被跳过", p.skills == {} and any("escape" in x for x in p.issues), p.issues)

root = make_plugin("skills-is-file")
write(os.path.join(root, "skills"), "not a dir")
p = AP.load_plugin(root)
check("skills位置类型错只禁用skills",
      "skills" in p.disabled_components and p.mcp_servers == {}, p.issues)

root = make_plugin("mcp-is-dir")
os.makedirs(os.path.join(root, "mcp.json"))
p = AP.load_plugin(root)
check("mcp.json是目录只禁用mcp",
      "mcp" in p.disabled_components and "mcp.json" in p.issues[0], p.issues)

root = make_plugin("mcp-escape-link")
os.makedirs(os.path.join(root, "skills", "ok"))
write(os.path.join(root, "skills", "ok", "SKILL.md"), skill_md("ok"))
os.symlink(outside, os.path.join(root, "mcp.json"))
p = AP.load_plugin(root)
check("mcp.json逃逸不影响skills",
      "mcp" in p.disabled_components and list(p.skills) == ["ok"], p.issues)

print("== MCP配置规则 ==")
def mcp_plugin(label, servers, **kw):
    return make_plugin("mcp-" + label, mcp={"$schema": AP.MCP_SCHEMA,
                                             "mcpServers": servers}, **kw)

root = mcp_plugin("url", {
    "ok-http-local": {"type": "streamable-http", "url": "http://localhost:8080/mcp"},
    "ok-http-ip": {"type": "streamable-http", "url": "http://[::1]:8080/mcp"},
    "bad-http-remote": {"type": "streamable-http", "url": "http://example.com/mcp"},
    "bad-userinfo": {"type": "streamable-http", "url": "https://u:p@example.com/mcp"},
    "bad-fragment": {"type": "streamable-http", "url": "https://example.com/mcp#x"},
    "bad-header-dup": {"type": "streamable-http", "url": "https://example.com/mcp",
                       "headers": {"X-A": "1", "x-a": "2"}},
    "bad-unknown-field": {"type": "stdio", "command": "python3", "shell": True},
    "bad-reserved-env": {"type": "stdio", "command": "python3",
                         "env": {"PLUGIN_DATA": "/tmp"}},
    "bad-cwd": {"type": "stdio", "command": "python3", "cwd": "../outside"},
    "bad-command-space": {"type": "stdio", "command": "python -m server"},
})
p = AP.load_plugin(root)
check("仅保留合法MCP条目",
      set(p.mcp_servers) == {"ok-http-local", "ok-http-ip"}, p.mcp_servers)
check("非法MCP条目逐条隔离",
      len([x for x in p.issues if "跳过无效MCP配置" in x]) == 8, p.issues)

root = make_plugin("mcp-bad-top", mcp={"$schema": AP.MCP_SCHEMA,
                                        "mcpServers": {"x": {"type": "stdio", "command": "x"}},
                                        "extra": 1})
p = AP.load_plugin(root)
check("mcp.json顶层未知字段禁用整个组件",
      "mcp" in p.disabled_components and p.mcp_servers == {}, p.issues)

root = make_plugin("mcp-bad-json", mcp="{bad json")
p = AP.load_plugin(root)
check("mcp.json坏JSON禁用整个组件", "mcp" in p.disabled_components, p.issues)

root = make_plugin("mcp-empty", mcp={"$schema": AP.MCP_SCHEMA, "mcpServers": {}})
p = AP.load_plugin(root)
check("空mcpServers合法", "mcp" not in p.disabled_components and p.mcp_servers == {}, p)

print("== hooks配置规则 ==")
root = make_plugin("hooks-mixed", hooks={
    "$schema": AP.HOOKS_SCHEMA,
    "hooks": {
        "SessionStart": [{"command": "./h"}, {"command": "../bad"},
                         {"command": "./h", "extra": 1}],
        "UserPromptSubmit": "not-an-array",
        "Unknown": [{"command": "./h"}],
        "Stop": [{"command": "./h", "extensions": {"com.example": []}}],
    },
})
p = AP.load_plugin(root)
check("hook有效handler保留", list(p.hooks) == ["SessionStart"]
      and len(p.hooks["SessionStart"]) == 1, p.hooks)
check("hook无效条目逐项跳过",
      any("UserPromptSubmit" in x for x in p.issues)
      and any("Unknown" in x for x in p.issues)
      and any("Stop" in x for x in p.issues), p.issues)

root = make_plugin("hooks-bad-top", hooks={"$schema": AP.HOOKS_SCHEMA,
                                           "hooks": {"Stop": [{"command": "./h"}]},
                                           "extra": 1})
p = AP.load_plugin(root)
check("hooks.json顶层未知字段禁用hooks",
      "hooks" in p.disabled_components and p.hooks == {}, p.issues)

print("== 插件目录扫描与空组件 ==")
base = os.path.join(TMP, "plugins")
os.makedirs(base)
make_plugin("plugins/alpha", mf=manifest("alpha"))
make_plugin("plugins/bad-manifest", mf={"name": "bad"})
plugins, failures = AP.discover_plugins(base, data_root=os.path.join(TMP, "data"))
check("扫描只加载合法插件", list(plugins) == ["alpha"], plugins)
check("扫描记录非法插件失败", len(failures) == 1 and "bad-manifest" in failures[0][0], failures)
plugins2, failures2 = AP.discover_plugins(os.path.join(TMP, "missing"))
check("插件目录不存在返回空", plugins2 == {} and failures2 == [])

root = make_plugin("only-manifest")
p = AP.load_plugin(root)
check("只有manifest的插件合法",
      p.skills == {} and p.mcp_servers == {} and p.hooks == {}
      and p.disabled_components == set(), p)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    for item in bad:
        print("FAIL:", item)
    sys.exit(1)