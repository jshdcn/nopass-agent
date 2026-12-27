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
    fh.write("AI_MODEL=base-model\nAI_API_KEY=base-key\nAGENT_ALLOW_SHELL=false\n")
pdir = os.path.join(tmp, "profiles")
os.makedirs(pdir)
with open(os.path.join(pdir, "hand.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_MODEL=hand-model\nAGENT_ALLOW_SHELL=true\n"
             "AGENT_SYS_ALLOWED_USERS=ou_owner\nAI_NAME=hand\n")
with open(os.path.join(pdir, "guest.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_MODEL=guest-model\n")

for k in ("AI_MODEL", "AI_API_KEY", "AGENT_ALLOW_SHELL",
          "AGENT_SYS_ALLOWED_USERS", "AI_NAME"):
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

print("== profile env 覆盖 ==")
base = C.load_config(base_env)
check("全局配置读取", base.get("AI_MODEL") == "base-model" and
      C.profile_allows_shell(base) is False, base)
hand = C.load_profile_config("hand", env_path=base_env, profiles_dir=pdir)
check("profile 覆盖模型", hand.get("AI_MODEL") == "hand-model", hand)
check("profile 继承未覆盖字段", hand.get("AI_API_KEY") == "base-key", hand)
check("profile 标记", hand.get("NOPASS_PROFILE") == "hand", hand)
check("profile 权限开关", C.profile_allows_shell(hand) is True, hand)
guest = C.load_profile_config("guest", env_path=base_env, profiles_dir=pdir)
check("未设权限默认关闭", C.profile_allows_shell(guest) is False, guest)
missing = C.load_profile_config("nobody", env_path=base_env, profiles_dir=pdir)
check("profile 文件缺失回退全局", missing.get("AI_MODEL") == "base-model", missing)

p, cfg = C.resolve_profile_config("feishu", "botA", "uid1", map_path=map_path,
                                  env_path=base_env, profiles_dir=pdir)
check("一次解析 profile+cfg", p == "hand" and cfg.get("AI_MODEL") == "hand-model", (p, cfg))
p, cfg = C.resolve_profile_config("feishu", "botC", "uid1", map_path=map_path,
                                  env_path=base_env, profiles_dir=pdir)
check("未映射返回空", p == "" and cfg == {}, (p, cfg))

# orchestrator 用桩 config（与其它离线回归一致）
if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    sys.modules["config"] = _stub
else:
    sys.modules["config"].load_config = lambda: {}

import orchestrator as O

O.chat = lambda messages, cfg, mock, allow_tools=True: "好的"
O._STORE = None
O._EXT = False
O._PENDING.clear()


def ctx(**kw):
    c = {"cfg": {}, "mock": True, "channel": "飞书", "chat_id": "oc_1",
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
cfg_hand = {"AGENT_SYS_ALLOWED_USERS": "u1"}
check("白名单内放行", O._sys_allowed(ctx(cfg=cfg_hand, sender="u1", local_trust=False)) is True)
check("白名单外拒绝", O._sys_allowed(ctx(cfg=cfg_hand, sender="u2", local_trust=False)) is False)
check("无白名单拒绝", O._sys_allowed(ctx(cfg={}, sender="u1", local_trust=False)) is False)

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

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)