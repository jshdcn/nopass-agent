"""接入层去重的离线回归：核心逻辑测公共 dedup 模块，三端只校验各自装配。

SDK 模块本机未安装，import adapter 前打桩；config / deliver / orchestrator /
dedup 走真实本地模块。
"""
import os
import sys
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
# 实装后自有代码在 /opt/nopass-agent；CI 先 dpkg -i 再跑测试，优先从安装布局导入，
# 本地未安装时回退到仓库 src/。
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

# ---- 桩掉未安装的渠道 SDK ----
if "config" not in sys.modules:
    _cfg = types.ModuleType("config")
    _cfg.load_config = lambda: {}
    _cfg.load_profile_config = lambda *_a, **_k: {}
    _cfg.resolve_profile_config = lambda *_a, **_k: ("", {})
    _cfg.profile_allows_shell = lambda _cfg: True
    sys.modules["config"] = _cfg

_ding = types.ModuleType("dingtalk_stream")
_ding.AckMessage = types.SimpleNamespace(STATUS_OK="OK")
_ding.ChatbotHandler = type("ChatbotHandler", (), {})
_ding.CallbackHandler = type(
    "CallbackHandler", (), {"TOPIC_CARD_CALLBACK": "/v1.0/card/instances/callback"}
)
_ding.ChatbotMessage = types.SimpleNamespace(from_dict=lambda d: d)
_ding.CardCallbackMessage = types.SimpleNamespace(from_dict=lambda d: d)
sys.modules["dingtalk_stream"] = _ding

_aibot = types.ModuleType("aibot")
_aibot.WSClient = object
_aibot.WSClientOptions = object
_aibot.generate_req_id = lambda *_a, **_k: "req-stub"
sys.modules["aibot"] = _aibot

_lark = types.ModuleType("lark_oapi")
_lark.Client = types.SimpleNamespace(builder=lambda: object())
_lark.ws = types.SimpleNamespace(Client=object)
_lark.LogLevel = types.SimpleNamespace(INFO="INFO")
sys.modules["lark_oapi"] = _lark

_im = types.ModuleType("lark_oapi.api.im.v1")
for _name in ("CreateMessageRequest", "CreateMessageRequestBody", "GetMessageRequest"):
    setattr(_im, _name, types.SimpleNamespace(builder=lambda: object()))
sys.modules["lark_oapi.api.im.v1"] = _im

_card_trigger = types.ModuleType(
    "lark_oapi.event.callback.model.p2_card_action_trigger"
)
_card_trigger.P2CardActionTriggerResponse = lambda *a, **k: {}
sys.modules["lark_oapi.event.callback.model.p2_card_action_trigger"] = _card_trigger

import dedup
import dingtalk_stream_server as DT
import wecom_aibot_server as WC
import feishu_ws_server as FS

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


print("== 公共去重表：首次放行 / 重复拦截 ==")
seen = dedup.make_seen()
check("首次放行", seen.first_seen("msg-a") is True)
check("同一标识重复被拦", seen.first_seen("msg-a") is False)
check("不同标识放行", seen.first_seen("msg-b") is True)
check("空标识放行（不拦）", seen.first_seen("") is True)

print("== 公共去重表：TTL 过期后放行 ==")
seen_ttl = dedup.make_seen(ttl=0)
check("ttl=0 首次登记", seen_ttl.first_seen("ttl-1") is True)
check("ttl=0 立即视为过期、重新放行", seen_ttl.first_seen("ttl-1") is True)

print("== 公共去重表：带锁与不带锁行为一致 ==")
seen_locked = dedup.make_seen(lock=threading.Lock())
check("带锁首次放行", seen_locked.first_seen("x") is True)
check("带锁重复被拦", seen_locked.first_seen("x") is False)

print("== 三端装配：各自持有去重表 ==")
check("钉钉装配去重表", isinstance(DT._seen, dedup.RecentSeen))
check("企微装配去重表", isinstance(WC._seen, dedup.RecentSeen))
check("飞书装配去重表", isinstance(FS._seen, dedup.RecentSeen))
check("飞书去重表带锁", FS._seen._lock is not None)
check("钉钉去重表无锁（单线程事件循环）", DT._seen._lock is None)
check("企微去重表无锁（单线程事件循环）", WC._seen._lock is None)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
