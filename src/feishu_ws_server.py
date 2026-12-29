#!/usr/bin/env python3
"""飞书智能机器人 - 长连接（WebSocket）/ Webhook 双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式由 FEISHU_MODE 选择：ws（默认长连接）/ webhook（HTTP 回调）/ both。
长连接出站 wss，无需公网入口；Webhook 模式监听本机 /lark，由 nginx 反代，
用 Encrypt Key 验签解密后复用同一套消息与卡片处理逻辑。

注意：飞书长连接同一应用可多客户端并存，消息会分发。
      本进程上线前，Hermes 侧飞书渠道必须已下线。

引用回复：飞书把被引用消息的原文放在 parent_id/root_id 指向的消息里，
不在本条 content.text 中。这里按 parent_id -> upper_message_id -> root_id
回退取到原消息 ID，反查正文后以 [Replying to: ...] 注入，AI 才看得到原文。

用法：python3 feishu_ws_server.py
"""
import json
import os
import sys
import threading

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageRequest,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTriggerResponse,
)
from dotenv import load_dotenv

from config import load_config, profile_allows_shell, resolve_profile_config
from deliver import deliver
from dedup import make_seen
from feishu_card import build_confirm_card, parse_card_action
from feishu_webhook import to_card_data, to_message_data, verify_inbound
from orchestrator import on_choice, respond
from receive import make_server

CHANNEL = "飞书"
CHANNEL_KEY = "feishu"

cfg = {}
agent_name = ""
bot_id = ""
_lark_client = None

# 接入层自己防重投：报文 message_id 只在本渠道去重用，不上交编排层。
# 飞书每条消息起独立线程处理，去重表带锁，检查与写入在临界区内完成。
_seen = make_seen(lock=threading.Lock())


def send_text(chat_id, text):
    """用应用身份往会话发一条文本。返回是否送达。

    编排层靠返回值统计拒收，所以必须如实返回，不能吞掉失败只记日志。
    """
    ok, detail = deliver(CHANNEL, chat_id, text)
    if not ok:
        print(f"[飞书] 发送失败: {detail}", flush=True)
    return ok


def _send_card(chat_id, card_json):
    """用应用身份发一条交互卡片。与 deliver 同进程、共用凭据，失败只记日志。"""
    if _lark_client is None:
        print("[飞书] 发卡片失败：客户端未初始化", flush=True)
        return
    try:
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("interactive")
            .content(card_json)
            .build()
        )
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(body)
            .build()
        )
        resp = _lark_client.im.v1.message.create(req)
        if not resp.success():
            print(
                f"[飞书] 发卡片失败: code={resp.code} msg={resp.msg}", flush=True
            )
    except Exception as exc:
        print(f"[飞书] 发卡片异常: {exc}", flush=True)


def run_actions(chat_id, actions, sender=""):
    """执行编排层的动作：text 直发；confirm 渲染成交互卡片；menu 尚未实现。"""
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            if not action.get("text"):
                continue        # 内容已流式推完，编排层会返回空文本动作
            send_text(chat_id, action["text"])
        elif kind == "confirm":
            _send_card(chat_id, build_confirm_card(action))
        else:
            print(f"[飞书] 暂不支持的动作：{kind}", flush=True)


def _text_from_content(msg_type, content_raw):
    """从消息 content（JSON 字符串）抽纯文本；text 与 post 都支持。"""
    try:
        c = json.loads(content_raw or "{}")
    except Exception:
        return ""
    if msg_type == "text":
        return (c.get("text") or "").strip()
    if msg_type == "post":
        parts = []
        for para in (c.get("content") or []):
            for node in para or []:
                if not isinstance(node, dict):
                    continue
                if node.get("tag") in ("text", "a"):
                    t = (node.get("text") or "").strip()
                    if t:
                        parts.append(t)
        return "\n".join(parts).strip()
    return ""


def _reply_target(message):
    """引用回复的父消息 ID：parent_id -> upper_message_id -> root_id。

    自引用（parent 指回自身）不算引用，避免把话题根消息误当引用原文。
    """
    mid = getattr(message, "message_id", "") or ""
    for field in ("parent_id", "upper_message_id", "root_id"):
        val = getattr(message, field, "") or ""
        if val and val != mid:
            return val
    return ""


def _fetch_message_text(message_id):
    """按 message_id 拉原消息正文；失败返回空串，绝不影响主流程。"""
    if not message_id or _lark_client is None:
        return ""
    try:
        req = GetMessageRequest.builder().message_id(message_id).build()
        resp = _lark_client.im.v1.message.get(req)
        data = getattr(resp, "data", None)
        items = getattr(data, "items", None) if data is not None else None
        if not items:
            return ""
        m = items[0]
        return _text_from_content(getattr(m, "msg_type", ""), getattr(m, "content", ""))
    except Exception as exc:
        print(f"[飞书] 取引用原消息失败: {exc}", flush=True)
        return ""


def handle_message(data):
    """解报文 -> 交给编排层 -> 执行动作。（在独立线程里跑）"""
    try:
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        if message is None:
            return
        if getattr(message, "message_type", "text") != "text":
            return

        try:
            content = json.loads(getattr(message, "content", "") or "{}")
        except Exception:
            return
        text = (content.get("text") or "").strip()

        # 群聊里 @机器人 会留下 "@_user_1" 这类占位，按 mentions 的 key 清掉
        for m in (getattr(message, "mentions", None) or []):
            key = getattr(m, "key", "") or ""
            if key:
                text = text.replace(key, "")
        text = text.strip()
        if not text:
            return

        msg_id = getattr(message, "message_id", "") or ""
        if not _seen.first_seen(msg_id):
            return

        # 引用回复：原文不在本条正文里，反查后注入给编排层（编排层只收到拼好的文本）
        quoted = _fetch_message_text(_reply_target(message))
        if quoted:
            text = f"[Replying to: {quoted}]\n{text}"

        chat_id = getattr(message, "chat_id", "") or ""
        if not chat_id:
            return

        sender = ""
        sender_type = ""
        sender_obj = getattr(event, "sender", None)
        sender_id = getattr(sender_obj, "sender_id", None)
        if sender_id is not None:
            sender = getattr(sender_id, "open_id", "") or ""
        if sender_obj is not None:
            sender_type = getattr(sender_obj, "sender_type", "") or ""
        # 机器人/应用自己发的消息按协议忽略
        if sender_type and sender_type != "user":
            return
        # 拿不到用户身份（含平台测试/探活流量）不进任何 profile，按协议直接结束
        if not sender:
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return

        actions = respond(text, {
            "cfg": pcfg, "profile": profile, "bot_id": bot_id,
            "mock": False, "channel": CHANNEL,
            "chat_id": chat_id, "sender": sender,
            "allow_shell": profile_allows_shell(pcfg),
            # 长命令进度：走 deliver 而不是回复通道，后台线程调用才安全
            "notify": lambda line: send_text(chat_id, line),
            # 本渠道已实现确认卡片渲染与回传，自报支持
            "confirm_supported": True,        })
        run_actions(chat_id, actions, sender)
    except Exception as exc:
        print(f"[飞书] 处理异常: {exc}", flush=True)


def on_message(data):
    """事件回调：必须立刻返回，重活丢线程，否则阻塞 ws 心跳。"""
    threading.Thread(target=handle_message, args=(data,), daemon=True).start()


def _card_ctx(data):
    """从卡片回传里还原会话上下文，供编排层校验（会话与点的人都要对上）。"""
    event = getattr(data, "event", None)
    context = getattr(event, "context", None)
    operator = getattr(event, "operator", None)
    chat_id = (getattr(context, "open_chat_id", "") or "") if context is not None else ""
    sender = (getattr(operator, "open_id", "") or "") if operator is not None else ""
    if not sender:
        return None
    profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
    if not profile:
        return None
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bot_id,
        "mock": False, "channel": CHANNEL,
        "chat_id": chat_id, "sender": sender,
        "allow_shell": profile_allows_shell(pcfg),
        "notify": lambda line: send_text(chat_id, line),
        "confirm_supported": True,
    }


def _handle_card_action(data):
    """按钮回传的执行体：解析 pid -> on_choice 按需执行 -> 结果发文本。（独立线程）"""
    try:
        pid, accept = parse_card_action(data)
        if not pid:
            return
        ctx = _card_ctx(data)
        if not ctx:
            return
        actions = on_choice(ctx, pid, accept)
        chat_id = ctx.get("chat_id", "")
        if chat_id:
            run_actions(chat_id, actions, ctx.get("sender", ""))
    except Exception as exc:
        print(f"[飞书] 卡片回传处理异常: {exc}", flush=True)


def on_card_action(data):
    """card.action.trigger 回调：立刻回 toast，重活丢线程。"""
    threading.Thread(target=_handle_card_action, args=(data,), daemon=True).start()
    return P2CardActionTriggerResponse(
        {"toast": {"type": "info", "content": "已收到"}}
    )


class _LocalManager:
    def names(self):
        return ["feishu"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def _process_http_event(event):
    """处理一条已验签的 HTTP 回调事件。"""
    try:
        kind = event.get("kind")
        payload = event.get("payload") or {}
        if kind == "message":
            on_message(to_message_data(payload))
        elif kind == "card_action":
            threading.Thread(target=_handle_card_action,
                             args=(to_card_data(payload),), daemon=True).start()
    except Exception as exc:
        print(f"[飞书 webhook] 处理异常: {exc}", flush=True)


def make_webhook_server(host="127.0.0.1", port=9001, on_event=None):
    """本机内部回调端口：由统一 receive 按 /lark 转发。"""
    def _dispatch(connector, event):
        if on_event is not None:
            on_event(event)

    return make_server(
        (host, port), _LocalManager(), _dispatch,
        {"/lark": "feishu"},
    )


def _resolve_mode(raw):
    value = (raw or "").strip().lower()
    if value in ("", "ws", "websocket", "long", "long-connection", "长连接"):
        return "ws"
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def main():
    global cfg, agent_name, bot_id, _lark_client
    load_dotenv("/etc/nopass-agent/env")

    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        print("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，无法启动飞书连接器。")
        return 1

    mode = _resolve_mode(os.getenv("FEISHU_MODE", "ws"))
    if not mode:
        print("FEISHU_MODE 只支持 ws / webhook / both。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)
    agent_name = os.getenv("AI_NAME", "").strip()
    bot_id = app_id
    _lark_client = lark.Client.builder().app_id(app_id).app_secret(app_secret).build()

    webhook_host = "127.0.0.1"
    webhook_port = 9001
    if mode in ("webhook", "both"):
        encrypt_key = os.getenv("FEISHU_ENCRYPT_KEY", "").strip()
        if not encrypt_key:
            print("Webhook 模式缺少 FEISHU_ENCRYPT_KEY，无法验签。")
            return 1
        webhook_host = os.getenv("FEISHU_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
        try:
            webhook_port = int(os.getenv("FEISHU_WEBHOOK_PORT", "9001") or "9001")
        except ValueError:
            print("FEISHU_WEBHOOK_PORT 不是合法端口。")
            return 1

    ws_client = None
    if mode in ("ws", "both"):
        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(on_message)
            .register_p2_card_action_trigger(on_card_action)
            .build()
        )
        ws_client = lark.ws.Client(
            app_id,
            app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )

    if mode == "ws":
        print("飞书长连接启动中…", flush=True)
        ws_client.start()
        return 0

    if mode == "both":
        def _run_ws():
            print("飞书长连接启动中…", flush=True)
            try:
                ws_client.start()
            except Exception as exc:
                print(f"[飞书] 长连接线程异常: {exc}", flush=True)
        threading.Thread(target=_run_ws, name="feishu-ws", daemon=True).start()

    server = make_webhook_server(webhook_host, webhook_port, _process_http_event)
    print(f"飞书 Webhook 启动中 {webhook_host}:{webhook_port} path=/lark mode={mode}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
