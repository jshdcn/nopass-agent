"""多 profile 配置与隔离的离线回归：映射表、profile env 覆盖、会话键与授权。"""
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
             "AI_BACKUP_BASE_URL=https://base-backup.example/v1\n"
             "AI_BACKUP_MODEL=base-backup\n"
             "AI_BACKUP_API_KEY=base-backup-key\n"
             "AI_SYSTEM_PROMPT=base-prompt\n"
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
             "AI_BACKUP_BASE_URL=https://hand-backup.example/v1\n"
             "AI_BACKUP_MODEL=hand-backup\n"
             "AI_BACKUP_API_KEY=hand-backup-key\n"
             "AI_SYSTEM_PROMPT=hand-prompt\n"
             "AGENT_ALLOW_SHELL=true\n"
             "AGENT_TOOLS=probe,propose\n"
             "AI_NAME=hand\n")
with open(os.path.join(pdir, "guest.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_BASE_URL=https://guest.example/v1\n"
             "AI_MODEL=guest-model\n")

for k in ("AI_BASE_URL", "AI_MODEL", "AI_API_KEY", "AI_BACKUP_BASE_URL",
          "AI_BACKUP_MODEL", "AI_BACKUP_API_KEY", "AI_SYSTEM_PROMPT",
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
check("hand 用自己的模型配置", hand.get("AI_MODEL") == "hand-model" and
      hand.get("AI_BASE_URL") == "https://hand.example/v1" and
      hand.get("AI_BACKUP_MODEL") == "hand-backup", hand)
check("hand 用自己的 API key", hand.get("AI_API_KEY") == "hand-key" and
      hand.get("AI_BACKUP_API_KEY") == "hand-backup-key", hand)
check("hand 用自己的系统提示词", hand.get("AI_SYSTEM_PROMPT") == "hand-prompt", hand)
check("hand 继承全局非敏感项", hand.get("AI_TIMEOUT") == "77", hand)
check("profile 标记", hand.get("NOPASS_PROFILE") == "hand", hand)
check("hand 权限开关", C.profile_allows_shell(hand) is True, hand)
check("hand 工具列表", hand.get("AGENT_TOOLS") == "probe,propose", hand)
guest = C.load_profile_config("guest", env_path=base_env, profiles_dir=pdir)
check("guest 用自己的模型配置", guest.get("AI_MODEL") == "guest-model" and
      guest.get("AI_BASE_URL") == "https://guest.example/v1", guest)
check("guest 不继承全局 API key", guest.get("AI_API_KEY") == "", guest)
check("guest 不继承全局备用配置", guest.get("AI_BACKUP_BASE_URL") == "" and
      guest.get("AI_BACKUP_MODEL") == "" and guest.get("AI_BACKUP_API_KEY") == "", guest)
check("guest 不继承全局系统提示词", guest.get("AI_SYSTEM_PROMPT") == "", guest)
check("guest 不继承全局权限开关", C.profile_allows_shell(guest) is False, guest)
check("guest 不继承全局工具列表", guest.get("AGENT_TOOLS") == "", guest)
check("guest 继承全局非敏感项", guest.get("AI_TIMEOUT") == "77" and
      guest.get("AI_NAME") == "base-name", guest)
missing = C.load_profile_config("nobody", env_path=base_env, profiles_dir=pdir)
check("profile 文件缺失时私有项全空",
      missing.get("AI_MODEL") == "" and missing.get("AI_BASE_URL") == "" and
      missing.get("AI_API_KEY") == "" and missing.get("AI_SYSTEM_PROMPT") == "" and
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
         "sender": "u1", "allow_shell": True, "local_trust": True}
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
check("allow_shell 开放放行",
      O._sys_allowed(ctx(allow_shell=True, local_trust=False)) is True)
check("allow_shell 关闭拒绝",
      O._sys_allowed(ctx(allow_shell=False, local_trust=False)) is False)
check("关着 allow_shell 不执行 /sys",
      "未在此渠道开放" in (O.match_shell("/sys id", ctx(allow_shell=False, local_trust=False)) or ""))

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
O.respond("hi", ctx(profile="guest", cfg={}, allow_shell=True, local_trust=True))
check("未配置 AGENT_TOOLS 不下发工具，即使 allow_shell/本机可信开放",
      seen == [False], seen)
seen.clear()
O.respond("hi", ctx(profile="hand", cfg={"AGENT_TOOLS": "probe"},
                    allow_shell=False, local_trust=False))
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
r = O.respond("查一下", ctx(profile="guest", cfg={}, allow_shell=True, local_trust=True))
check("未配置工具不执行 probe", not called, called)
check("未配置工具收到提示",
      bool(r) and "未开放工具" in r[0].get("text", ""), r)

loop["n"] = 0
r = O.respond("查一下", ctx(profile="hand", cfg={"AGENT_TOOLS": "probe"},
                            allow_shell=False, local_trust=False))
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
custom = PA.build_system_prompt(system_prompt="自定义人设", has_shell=False)
check("AI_SYSTEM_PROMPT 可覆盖人设", custom.startswith("自定义人设") and "/sys" not in custom,
      custom)

p_plain = O._system_prompt("k", ctx(cfg={"AI_SYSTEM_PROMPT": "手工人设"},
                                    allow_shell=False, local_trust=False))
check("worker 提示词按 profile 配置且无 /sys",
      "手工人设" in p_plain and "/sys" not in p_plain and "调用提供的工具" not in p_plain,
      p_plain)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)