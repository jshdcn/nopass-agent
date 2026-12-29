"""企业微信确认卡片的离线回归：纯函数 + HTTP 回调归一化 + 长连接动作分派。"""
import asyncio
import base64
import json
import os
import re
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "wecom_card.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

# 离线测试不依赖企微原生 SDK；常驻服务模块只做导入占位。
_aibot = types.ModuleType("aibot")
class _Stub:
    def __init__(self, *args, **kwargs):
        pass
_aibot.WSClient = _Stub
_aibot.WSClientOptions = _Stub
_aibot.generate_req_id = lambda prefix="": "req"
sys.modules["aibot"] = _aibot

import wecom_aibot_server as WS  # noqa: E402
import wecom_card as C  # noqa: E402
import wecom_webhook as WW  # noqa: E402
from wecom_webhook import WeComCrypto  # noqa: E402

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


ACTION = {
    "type": "confirm", "id": "pid-123", "text": "/sys df -h",
    "yes": "接受", "no": "拒绝",
}

print("== 卡片构造 ==")
body = C.build_confirm_card(ACTION)
card = body["template_card"]
check("消息类型固定为 template_card",
      body.get("msgtype") == "template_card" and isinstance(card, dict), body)
check("卡片类型为按钮交互", card.get("card_type") == "button_interaction", card)
check("命令正文在卡片副标题", card.get("sub_title_text") == "/sys df -h", card)
check("主标题与辅助文案", card.get("main_title") == {
    "title": "命令确认", "desc": "请确认是否执行"}, card)
buttons = card.get("button_list") or []
check("两个按钮且文案来自动作",
      len(buttons) == 2 and buttons[0].get("text") == "接受"
      and buttons[1].get("text") == "拒绝", buttons)
check("task_id 仅数字字母和 _-@ 且不超过 128 字节",
      bool(re.fullmatch(r"[0-9A-Za-z_\-@]{1,128}", card.get("task_id") or "")),
      card.get("task_id"))
p_yes = C.parse_confirm_key(buttons[0]["key"])
p_no = C.parse_confirm_key(buttons[1]["key"])
check("接受按钮 key 回传 (pid, True)",
      p_yes == ("pid-123", True), (p_yes, buttons[0]))
check("拒绝按钮 key 回传 (pid, False)",
      p_no == ("pid-123", False), (p_no, buttons[1]))
check("按钮 key 不含命令正文",
      all("/sys" not in b["key"] for b in buttons), buttons)
long_action = dict(ACTION, text="/sys " + "a" * 300, yes="确认执行这个很长的按钮文案")
long_card = C.build_confirm_card(long_action)["template_card"]
check("超长命令与按钮文案按建议截断",
      len(long_card["sub_title_text"]) == C.SUBTITLE_MAX
      and len(long_card["button_list"][0]["text"]) <= C.BUTTON_TEXT_MAX,
      long_card)
try:
    C.build_confirm_card({"type": "confirm", "text": "x"})
    missing_rejected = False
except ValueError:
    missing_rejected = True
check("缺少 id 拒绝构造", missing_rejected)

print("== 点击事件解析 ==")
nested_event = {
    "eventtype": "template_card_event",
    "template_card_event": {
        "card_type": "button_interaction",
        "event_key": buttons[0]["key"],
        "task_id": card["task_id"],
    },
}
flat_event = {
    "eventtype": "template_card_event",
    "card_type": "button_interaction",
    "event_key": buttons[1]["key"],
    "task_id": card["task_id"],
}
check("嵌套 template_card_event 解析",
      C.parse_confirm_choice(nested_event) == ("pid-123", True))
check("扁平事件字段兼容解析",
      C.parse_confirm_choice(flat_event) == ("pid-123", False))
for name, raw in [
    ("空 key", ""),
    ("非 JSON key", "confirm:pid:yes"),
    ("非确认动作", json.dumps({"a": "other", "pid": "p", "ok": True})),
    ("缺少 pid", json.dumps({"a": "confirm", "ok": True})),
    ("ok 非布尔", json.dumps({"a": "confirm", "pid": "p", "ok": "yes"})),
]:
    check(name + " 返回空结果", C.parse_confirm_key(raw) == ("", None),
          C.parse_confirm_key(raw))

payload = {
    "msgid": "wc-evt-1",
    "aibotid": "bot_wc",
    "from": {"userid": "u1"},
    "chatid": "c1",
    "chattype": "single",
    "response_url": "https://example.invalid/response",
    "msgtype": "event",
    "event": nested_event,
}
parsed = C.card_action_from_payload(payload)
check("完整回调报文提取点击动作",
      parsed == {"pid": "pid-123", "accept": True, "task_id": card["task_id"]},
      parsed)
check("非事件报文忽略", C.card_action_from_payload(
    {"msgtype": "text", "text": {"content": "hi"}}) is None)
check("其他事件类型忽略", C.card_action_from_payload({
    "msgtype": "event", "event": {"eventtype": "enter_chat"}}) is None)

print("== HTTP 回调验签与归一化 ==")
AES_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode().rstrip("=")
os.environ["WECOM_BOT_TOKEN"] = "wctok"
os.environ["WECOM_BOT_ENCODING_AES_KEY"] = AES_KEY
os.environ["WECHAT_BOT_ID"] = "bot_wc"
os.environ["WECOM_BOT_ID"] = "bot_wc"
crypt = WeComCrypto("wctok", AES_KEY)
ts, nonce = "1700000000", "wcnonce"
encrypted = crypt.encrypt(json.dumps(payload, ensure_ascii=False))
sig = crypt.signature(ts, nonce, encrypted)
resp = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [sig], "timestamp": [ts], "nonce": [nonce]},
    "headers": {},
    "body_b64": base64.b64encode(
        json.dumps({"encrypt": encrypted}).encode()).decode(),
})
events = resp.get("events") or []
check("模板卡片事件 ACK 成功并产出卡片事件",
      resp.get("status") == 200 and len(events) == 1
      and events[0].get("kind") == "card_action"
      and events[0].get("sender") == "u1"
      and events[0].get("chat_id") == "c1"
      and events[0].get("pid") == "pid-123"
      and events[0].get("accept") is True
      and events[0].get("task_id") == card["task_id"]
      and events[0].get("confirm_supported") is True, resp)
check("卡片事件保留排重键与 response_url",
      events and events[0].get("dedup_key") == "wc-evt-1"
      and events[0].get("response_url") == "https://example.invalid/response",
      events)
ack = json.loads(resp["body"])
check("卡片事件 ACK 是加密响应",
      "encrypt" in ack and crypt.decrypt(ack["encrypt"]) == "success", ack)

text_payload = {
    "msgid": "wc-msg-2", "aibotid": "bot_wc",
    "from": {"userid": "u1"}, "chatid": "c1",
    "response_url": "https://example.invalid/response",
    "msgtype": "text", "text": {"content": "你好"},
}
enc2 = crypt.encrypt(json.dumps(text_payload, ensure_ascii=False))
sig2 = crypt.signature(ts, nonce, enc2)
resp2 = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [sig2], "timestamp": [ts], "nonce": [nonce]},
    "headers": {},
    "body_b64": base64.b64encode(
        json.dumps({"encrypt": enc2}).encode()).decode(),
})
check("普通消息事件上报 confirm_supported=True",
      len(resp2.get("events") or []) == 1
      and resp2["events"][0].get("kind") == "message"
      and resp2["events"][0].get("confirm_supported") is True, resp2)

other_evt = {
    "msgid": "wc-evt-2", "aibotid": "bot_wc",
    "from": {"userid": "u1"},
    "msgtype": "event", "event": {"eventtype": "enter_chat"},
}
enc3 = crypt.encrypt(json.dumps(other_evt, ensure_ascii=False))
sig3 = crypt.signature(ts, nonce, enc3)
resp3 = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [sig3], "timestamp": [ts], "nonce": [nonce]},
    "headers": {},
    "body_b64": base64.b64encode(
        json.dumps({"encrypt": enc3}).encode()).decode(),
})
check("其他事件仍只 ACK 不派发",
      resp3.get("status") == 200 and resp3.get("events") == [], resp3)

print("== 企微服务动作分派 ==")


class _FakeWS:
    def __init__(self):
        self.calls = []

    async def reply_stream(self, frame, stream_id, content, finish):
        self.calls.append(("reply_stream", frame, content, finish))

    async def reply_template_card(self, frame, card):
        self.calls.append(("reply_template_card", frame, card))

    async def send_message(self, chat_id, body):
        self.calls.append(("send_message", chat_id, body))


fake = _FakeWS()
frame = {"headers": {"req_id": "r1"}}
asyncio.run(WS._send_ws_actions(fake, frame, "u1", [ACTION]))
reply = [c for c in fake.calls if c[0] == "reply_template_card"]
check("长连接确认动作调用 reply_template_card",
      len(reply) == 1 and reply[0][1] is frame
      and reply[0][2].get("card_type") == "button_interaction"
      and C.parse_confirm_choice({"template_card_event": {
          "event_key": reply[0][2]["button_list"][0]["key"]}})
      == ("pid-123", True), fake.calls)

fake2 = _FakeWS()
asyncio.run(WS._send_ws_actions(fake2, frame, "u1", [
    {"type": "text", "text": "普通回复"}]))
check("长连接文本动作仍走 reply_stream",
      len(fake2.calls) == 1 and fake2.calls[0][0] == "reply_stream"
      and fake2.calls[0][2] == "普通回复" and fake2.calls[0][3] is True,
      fake2.calls)

fake3 = _FakeWS()
asyncio.run(WS._send_ws_actions(fake3, None, "u1", [
    {"type": "text", "text": "已执行"}]))
check("卡片点击后的结果用 send_message 发回",
      len(fake3.calls) == 1 and fake3.calls[0][0] == "send_message"
      and fake3.calls[0][1] == "u1"
      and fake3.calls[0][2] == {
          "msgtype": "markdown", "markdown": {"content": "已执行"}},
      fake3.calls)

ws_ctx = WS._ws_ctx("p1", {"AGENT_ALLOW_SHELL": "true"}, "bot_wc",
                    "u1", "u1", lambda line: True, reply_text="原消息")
check("长连接上下文字段完整",
      ws_ctx.get("confirm_supported") is True
      and ws_ctx.get("reply_text") == "原消息"
      and ws_ctx.get("allow_shell") is True
      and ws_ctx.get("profile") == "p1", ws_ctx)

http_ctx = WS._http_ctx({"reply_text": "原消息"}, "p1",
                        {"AGENT_ALLOW_SHELL": "true"}, "bot_wc", "u1", "c1")
check("HTTP 上下文字段完整",
      http_ctx.get("confirm_supported") is True
      and http_ctx.get("reply_text") == "原消息"
      and http_ctx.get("chat_id") == "c1", http_ctx)

print("== HTTP 出站调用 ==")


class _FakeResp:
    status_code = 200

    def json(self):
        return {"errcode": 0}


captured = {}


def _fake_post(url, **kwargs):
    captured["url"] = url
    captured.update(kwargs)
    return _FakeResp()


WS._response_urls.clear()
WS._put_response_url("c1", "https://example.invalid/response")
orig_post = WS.requests.post
WS.requests.post = _fake_post
orig_resolve = WS.resolve_profile_config
orig_respond = WS.respond
orig_choice = WS.on_choice
try:
    WS.resolve_profile_config = lambda *a: ("p1", {"AGENT_ALLOW_SHELL": "true"})
    WS.respond = lambda text, ctx: [ACTION]
    WS._process_http_event({
        "kind": "message", "sender": "u1", "chat_id": "c1",
        "text": "/sys df -h", "dedup_key": "http-msg-1",
        "response_url": "https://example.invalid/response",
        "bot_id": "bot_wc",
    })
    body = captured.get("json") or {}
    check("HTTP 确认动作经 response_url 发模板卡片",
          body.get("msgtype") == "template_card"
          and body.get("template_card", {}).get("card_type") == "button_interaction"
          and body.get("template_card", {}).get("task_id"), captured)

    called = {}
    captured.clear()
    def _choice(ctx, pid, accept):
        called.update(ctx=ctx, pid=pid, accept=accept)
        return [{"type": "text", "text": "已执行"}]
    WS.on_choice = _choice
    WS._process_http_event({
        "kind": "card_action", "sender": "u1", "chat_id": "c1",
        "pid": "pid-123", "accept": True, "dedup_key": "http-evt-1",
        "response_url": "https://example.invalid/response",
        "bot_id": "bot_wc",
    })
    check("HTTP 卡片点击进入 on_choice 并回结果",
          called.get("pid") == "pid-123" and called.get("accept") is True
          and called.get("ctx", {}).get("confirm_supported") is True
          and captured.get("json") == {
              "msgtype": "markdown", "markdown": {"content": "已执行"}},
          (called, captured))
finally:
    WS.requests.post = orig_post
    WS.resolve_profile_config = orig_resolve
    WS.respond = orig_respond
    WS.on_choice = orig_choice

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)