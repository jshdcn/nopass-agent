"""多 profile 配置与隔离的离线回归：映射表、profile env 覆盖、会话键与授权。"""
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

# 先测真实 config，再把 orchestrator 需要的模块桩好
import config as C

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


tmp = tempfile.mkdtemp()
base_env = os.path.join(tmp, "env")
with open(base_env, "w", encoding="utf-8") as fh:
    fh.write("AI_BASE_URL=https://base.example/v1\n"
             "AI_MODEL=base-model\n"
             "AI_API_KEY=base-key\n"
             'AI_FALLBACKS=[{"base_url":"https://base-backup.example/v1","model":"base-backup","api_key":"base-backup-key"}]\n'
             "AI_TIMEOUT=77\n"
             "AI_NAME=base-name\n"
             "AGENT_ALLOW_SHELL=true\n"
             "AGENT_TOOLS=probe,propose\n")
pdir = os.path.join(tmp, "profiles")
os.makedirs(pdir)
with open(os.path.join(pdir, "hand.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_BASE_URL=https://hand.example/v1\n"
             "AI_MODEL=hand-model\n"
             "AI_API_KEY=hand-key\n"
             'AI_FALLBACKS=[{"base_url":"https://hand-backup.example/v1","model":"hand-backup","api_key":"hand-backup-key"}]\n'
             "AGENT_ALLOW_SHELL=true\n"
             "AGENT_TOOLS=probe,propose\n"
             "AI_NAME=hand\n")
with open(os.path.join(pdir, "guest.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_BASE_URL=https://guest.example/v1\n"
             "AI_MODEL=guest-model\n")

for k in ("AI_BASE_URL", "AI_MODEL", "AI_API_KEY", "AI_FALLBACKS",
          "AI_TIMEOUT", "AGENT_ALLOW_SHELL", "AGENT_TOOLS", "AI_NAME"):
    os.environ.pop(k, None)

map_path = os.path.join(tmp, "profiles.map")
with open(map_path, "w", encoding="utf-8") as fh:
    fh.write("# channel bot_id uid profile\n"
             "feishu botA uid1 hand\n"
             "feishu botA uid2 guest\n"
             "dingtalk botD corpA:uid1 hand\n"
             "dingtalk botD corpB:uid1 guest\n"
             "bad-line\n"
             "wecom botB uid1 hand\n"
             "飞书 botF uid9 guest\n")

print("== 映射表 ==")
check("精确命中", C.resolve_profile("feishu", "botA", "uid1", map_path=map_path) == "hand")
check("同一 bot 不同 uid", C.resolve_profile("feishu", "botA", "uid2", map_path=map_path) == "guest")
check("不同 bot 不串", C.resolve_profile("feishu", "botC", "uid1", map_path=map_path) == "")
check("不同渠道同 bot 不串", C.resolve_profile("dingtalk", "botA", "uid1", map_path=map_path) == "")
check("同 uid 不同渠道各自命中",
      C.resolve_profile("dingtalk", "botD", "corpA:uid1", map_path=map_path) == "hand"
      and C.resolve_profile("wecom", "botB", "uid1", map_path=map_path) == "hand")
check("钉钉同 bot 同 staffId 按企业区分",
      C.resolve_profile("dingtalk", "botD", "corpB:uid1", map_path=map_path) == "guest")
check("中文渠道别名", C.resolve_profile("feishu", "botF", "uid9", map_path=map_path) == "guest")
check("缺 uid 不命中", C.resolve_profile("feishu", "botA", "", map_path=map_path) == "")
check("缺 bot 不命中", C.resolve_profile("feishu", "", "uid1", map_path=map_path) == "")
check("缺渠道不命中", C.resolve_profile("", "botA", "uid1", map_path=map_path) == "")
check("映射表不存在返回空", C.resolve_profile("feishu", "botA", "uid1",
                                            map_path=os.path.join(tmp, "no.map")) == "")

print("== profile env 边界 ==")
base = C.load_config(base_env)
check("全局配置读取", base.get("AI_MODEL") == "base-model" and
      base.get("AI_API_KEY") == "base-key" and
      base.get("AGENT_TOOLS") == "probe,propose" and
      C.profile_allows_shell(base) is True, base)
hand = C.load_profile_config("hand", env_path=base_env, profiles_dir=pdir)
hand_fb = json.loads(hand.get("AI_FALLBACKS") or "[]")
check("hand 用自己的模型配置", hand.get("AI_MODEL") == "hand-model" and
      hand.get("AI_BASE_URL") == "https://hand.example/v1" and
      hand_fb and hand_fb[0].get("model") == "hand-backup", hand)
check("hand 用自己的 API key", hand.get("AI_API_KEY") == "hand-key" and
      hand_fb and hand_fb[0].get("api_key") == "hand-backup-key", hand)
check("hand 继承全局非敏感项", hand.get("AI_TIMEOUT") == "77", hand)
check("profile 标记", hand.get("NOPASS_PROFILE") == "hand", hand)
check("hand 权限开关", C.profile_allows_shell(hand) is True, hand)
check("hand 工具列表", hand.get("AGENT_TOOLS") == "probe,propose", hand)
guest = C.load_profile_config("guest", env_path=base_env, profiles_dir=pdir)
check("guest 用自己的模型配置", guest.get("AI_MODEL") == "guest-model" and
      guest.get("AI_BASE_URL") == "https://guest.example/v1", guest)
check("guest 不继承全局 API key", guest.get("AI_API_KEY") == "", guest)
check("guest 不继承全局备选配置", guest.get("AI_FALLBACKS") == "", guest)
check("guest 不继承全局权限开关", C.profile_allows_shell(guest) is False, guest)
check("guest 不继承全局工具列表", guest.get("AGENT_TOOLS") == "", guest)
check("guest 继承全局非敏感项", guest.get("AI_TIMEOUT") == "77" and
      guest.get("AI_NAME") == "base-name", guest)
missing = C.load_profile_config("nobody", env_path=base_env, profiles_dir=pdir)
check("profile 文件缺失时私有项全空",
      missing.get("AI_MODEL") == "" and missing.get("AI_BASE_URL") == "" and
      missing.get("AI_API_KEY") == "" and
      missing.get("AGENT_TOOLS") == "" and C.profile_allows_shell(missing) is False,
      missing)
check("profile 文件缺失仍继承共享项", missing.get("AI_TIMEOUT") == "77", missing)

p, cfg = C.resolve_profile_config("feishu", "botA", "uid1", map_path=map_path,
                                  env_path=base_env, profiles_dir=pdir)
check("一次解析 profile+cfg", p == "hand" and cfg.get("AI_MODEL") == "hand-model"
      and cfg.get("AI_API_KEY") == "hand-key", (p, cfg))
p, cfg = C.resolve_profile_config("feishu", "botC", "uid1", map_path=map_path,
                                  env_path=base_env, profiles_dir=pdir)
check("未映射返回空", p == "" and cfg == {}, (p, cfg))

# orchestrator 用桩 config（与其它离线回归一致）
if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    _stub.profile_allows_shell = lambda cfg: str(
        (cfg or {}).get("AGENT_ALLOW_SHELL") or "").strip().lower() in (
            "1", "true", "yes", "on")
    sys.modules["config"] = _stub
else:
    sys.modules["config"].load_config = lambda: {}

import orchestrator as O

O.chat = lambda messages, cfg, mock, allow_tools=True: "好的"
O._STORE = None
O._EXT = False
O._PENDING.clear()


def ctx(**kw):
    c = {"cfg": {"AGENT_TOOLS": "probe,propose"}, "mock": True,
         "channel": "飞书", "chat_id": "oc_1",
         "sender": "u1", "allow_shell": True}
    c.update(kw)
    return c


print("== profile 会话隔离 ==")
O.respond("A 的消息", ctx(profile="alice"))
O.respond("B 的消息", ctx(profile="bob"))
O.respond("默认的消息", ctx())
hist_a = O.store().history("alice:飞书:oc_1")
hist_b = O.store().history("bob:飞书:oc_1")
hist_plain = O.store().history("飞书:oc_1")
check("alice 历史独立",
      len(hist_a) == 2 and hist_a[0]["content"] == "A 的消息"
      and "B 的消息" not in str(hist_a), hist_a)
check("bob 历史独立",
      len(hist_b) == 2 and hist_b[0]["content"] == "B 的消息"
      and "A 的消息" not in str(hist_b), hist_b)
check("无 profile 仍是旧键",
      len(hist_plain) == 2 and hist_plain[0]["content"] == "默认的消息", hist_plain)

print("== profile 命令授权 ==")
check("allow_shell 开放放行", O._sys_allowed(ctx(allow_shell=True)) is True)
check("allow_shell 关闭拒绝", O._sys_allowed(ctx(allow_shell=False)) is False)
check("关着 allow_shell 不执行 /sys",
      "未在此渠道开放" in (O.match_shell("/sys id", ctx(allow_shell=False)) or ""))
check("local_trust 这类字段不能绕过 profile 授权",
      O._sys_allowed(ctx(allow_shell=False, local_trust=True)) is False)

print("== 确认卡片按 profile 校验 ==")
O._PENDING.clear()


def propose_once(messages, cfg, mock, allow_tools=True):
    return {
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "propose",
                         "arguments": '{"command": "/status"}'},
        }],
    }


O.chat = propose_once
r = O.respond("看下状态", ctx(profile="alice", confirm_supported=True))
check("alice 登记待确认", bool(r) and r[0]["type"] == "confirm", r)
pid = r[0]["id"] if r else ""
res = O.on_choice(ctx(profile="bob", confirm_supported=True), pid)
check("bob 不能消费 alice 的确认", res == [], res)

print("== 工具按 profile 配置，与 allow_shell 独立 ==")
seen = []


def record_chat(messages, cfg, mock, allow_tools=True):
    seen.append(allow_tools)
    return {"role": "assistant", "content": "好的"}


O.chat = record_chat
O.respond("hi", ctx(profile="guest", cfg={"AGENT_PLUGINS": "none"}, allow_shell=True))
check("未配置 AGENT_TOOLS 不下发工具，即使 allow_shell/本机可信开放",
      seen == [False], seen)
seen.clear()
O.respond("hi", ctx(profile="hand", cfg={"AGENT_TOOLS": "probe"},
                    allow_shell=False))
check("配置了 probe 就下发工具，与 allow_shell 无关", seen == [True], seen)

called = []
loop = {"n": 0}


def probe_once(messages, cfg, mock, allow_tools=True):
    loop["n"] += 1
    if loop["n"] == 1:
        return {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "p1", "type": "function",
                "function": {"name": "probe", "arguments": '{"command": "id"}'},
            }],
        }
    return {"role": "assistant", "content": "完成"}


O._exec_probe = lambda *a, **kw: called.append(a) or "x"
O.chat = probe_once
r = O.respond("查一下", ctx(profile="guest", cfg={"AGENT_PLUGINS": "none"}, allow_shell=True))
check("未配置工具不执行 probe", not called, called)
check("未配置工具收到提示",
      bool(r) and "未开放工具" in r[0].get("text", ""), r)

loop["n"] = 0
r = O.respond("查一下", ctx(profile="hand", cfg={"AGENT_TOOLS": "probe"},
                            allow_shell=False))
check("AGENT_TOOLS 配了 probe 即可执行，不受 allow_shell 限制",
      len(called) == 1 and bool(r) and r[0].get("text") == "完成", (called, r))

pn = {"n": 0}


def propose_once_then_done(messages, cfg, mock, allow_tools=True):
    pn["n"] += 1
    if pn["n"] == 1:
        return {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "c2", "type": "function",
                "function": {"name": "propose", "arguments": '{"command": "/status"}'},
            }],
        }
    return {"role": "assistant", "content": "好的"}


O.chat = propose_once_then_done
r = O.respond("看下状态", ctx(profile="hand", cfg={"AGENT_TOOLS": "probe"},
                              confirm_supported=True))
check("工具列表里没有 propose 时不渲染确认卡片",
      len(r) == 1 and r[0].get("type") == "text", r)
check("未在工具列表的 propose 收到未开放回执", any(
    "未在当前 profile 开放" in (m.get("content") or "")
    for m in O.store().history("hand:飞书:oc_1")), O.store().history("hand:飞书:oc_1"))

print("== 系统提示词按能力区分 ==")
import nopass_agent as PA

plain = PA.build_system_prompt()
check("普通用户提示词不提 /sys 和工具", "/sys" not in plain and "工具" not in plain, plain)
with_tools = PA.build_system_prompt(has_tools=True, has_shell=False)
check("有工具的 profile 才提示工具", "调用提供的工具" in with_tools and "/sys" not in with_tools,
      with_tools)
with_shell = PA.build_system_prompt(has_tools=True, has_shell=True)
check("有执行权限的 profile 才提示 /sys", "/sys" in with_shell, with_shell)
p_plain = O._system_prompt("k", ctx(cfg={"AGENT_PLUGINS": "none"}, allow_shell=False))
check("无工具无执行权限的 profile 提示词不含工具和 /sys",
      "调用提供的工具" not in p_plain and "/sys" not in p_plain, p_plain)
p_tools = O._system_prompt("k", ctx(cfg={"AGENT_TOOLS": "probe"},
                                    allow_shell=False))
check("有工具的 profile 只出现工具段",
      "调用提供的工具" in p_tools and "/sys" not in p_tools, p_tools)
p_shell = O._system_prompt(
    "k", ctx(cfg={"AGENT_ALLOW_SHELL": "true", "AGENT_PLUGINS": "none"}, allow_shell=False))
check("有执行权限的 profile 才出现 /sys 段（按 profile 配置判断）",
      "/sys" in p_shell and "调用提供的工具" not in p_shell, p_shell)
p_ctx = O._system_prompt("k", ctx(cfg={}, allow_shell=True))
check("上下文里的 allow_shell 不能替代 profile 的 AGENT_ALLOW_SHELL",
      "/sys" not in p_ctx, p_ctx)

print("== 备选模型链 ==")
main_cfg = {"AI_BASE_URL": "https://main.example/v1/", "AI_MODEL": "m",
            "AI_API_KEY": "k"}
tg = PA._targets(dict(main_cfg))
check("无 AI_FALLBACKS 只有主模型",
      tg == [("https://main.example/v1", "m", "k")], tg)
tg = PA._targets(dict(main_cfg, AI_FALLBACKS=json.dumps([
    {"model": "same-provider"},
    {"base_url": "https://other.example/v1", "model": "b2", "api_key": "k2"},
    {"base_url": "https://third.example/v1", "model": "b3", "api_key": "k3"},
])))
check("只读前 2 个备选，连同主模型共 3 个候选",
      len(tg) == 3
      and tg[1] == ("https://main.example/v1", "same-provider", "k")
      and tg[2] == ("https://other.example/v1", "b2", "k2"), tg)
tg = PA._targets(dict(main_cfg, AI_FALLBACKS=json.dumps([
    {"base_url": "https://other.example/v1", "model": "b-no-key"},
])))
check("跨供应商备选未配 api_key 时跳过，不拿主 key 顶",
      tg == [("https://main.example/v1", "m", "k")], tg)
tg = PA._targets(dict(main_cfg, AI_FALLBACKS="{not-json"))
check("AI_FALLBACKS 非法 JSON 时忽略备选、主模型照常",
      tg == [("https://main.example/v1", "m", "k")], tg)
tg = PA._targets(dict(main_cfg, AI_FALLBACKS=json.dumps({"model": "x"})))
check("AI_FALLBACKS 不是数组时忽略备选",
      tg == [("https://main.example/v1", "m", "k")], tg)
check("DEFAULTS 不再保留废弃配置键",
      not (set(C.DEFAULTS) & {
          "AI_BACKUP_MODEL", "AI_BACKUP2_MODEL", "GOOGLE_API_KEY", "RAG_API_KEY",
          "WECHAT_APP_ID", "FEISHU_VERIFICATION_TOKEN", "LISTEN_HOST",
          "AGENT_MODE", "HEARTBEAT_ENABLED", "LOG_LEVEL", "WELCOME_TEXT"}),
      sorted(C.DEFAULTS))
check("PROFILE_ONLY_KEYS 只含 AI_FALLBACKS 一个备选键",
      "AI_FALLBACKS" in C.PROFILE_ONLY_KEYS
      and not any(k.startswith("AI_BACKUP") for k in C.PROFILE_ONLY_KEYS),
      sorted(C.PROFILE_ONLY_KEYS))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)