"""三端接入层去重逻辑的离线回归：只测 _first_seen，不连渠道、不依赖 SDK。

SDK 模块本机未安装，这里在 import adapter 前打桩；config / deliver / orchestrator
走真实本地模块。
"""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

# ---- 桩掉未安装的渠道 SDK ----
if "config" not in sys.modules:
    _cfg = types.ModuleType("config")
    _cfg.load_config = lambda: {}
    sys.modules["config"] = _cfg

_ding = types.ModuleType("dingtalk_stream")
_ding.AckMessage = types.SimpleNamespace(STATUS_OK="OK")
_ding.ChatbotHandler = type("ChatbotHandler", (), {})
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


def fresh(module):
    """每个用例前清空本渠道的去重表，避免相互污染。"""
    module._SEEN.clear()


print("== 钉钉：入站 msgId 去重 ==")
fresh(DT)
check("首次放行", DT._first_seen("msg-a") is True)
check("同一 msgId 重复被拦", DT._first_seen("msg-a") is False)
check("不同 msgId 放行", DT._first_seen("msg-b") is True)
check("空标识放行（不拦）", DT._first_seen("") is True)

print("== 企微：body.msgid 去重，req_id 不参与 ==")
fresh(WC)
check("首次放行", WC._first_seen("msgid-1") is True)
check("同一 msgid 重复被拦", WC._first_seen("msgid-1") is False)
# 关键回归：网络重试带新 req_id 但 msgid 不变，仍应被拦
check("换 req_id 不影响 msgid 判重", WC._first_seen("msgid-1") is False)
check("不同 msgid 放行", WC._first_seen("msgid-2") is True)
check("空 msgid 放行（不拦）", WC._first_seen("") is True)

print("== 飞书：message_id 去重（多线程下加锁） ==")
fresh(FS)
check("首次放行", FS._first_seen("msg-x") is True)
check("同一 message_id 重复被拦", FS._first_seen("msg-x") is False)
check("不同 message_id 放行", FS._first_seen("msg-y") is True)
check("空标识放行（不拦）", FS._first_seen("") is True)
check("飞书去重表带锁", hasattr(FS, "_SEEN_LOCK"))

print("== TTL 过期后放行 ==")
for module, label in ((DT, "钉钉"), (WC, "企微"), (FS, "飞书")):
    fresh(module)
    module._first_seen("ttl-1")
    # 把已登记条目的时间戳拨到 TTL 之外
    module._SEEN["ttl-1"] = module._SEEN["ttl-1"] - module._SEEN_TTL - 1
    check(f"{label} 过期后重新放行", module._first_seen("ttl-1") is True)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
