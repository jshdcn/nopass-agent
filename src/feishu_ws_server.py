#!/usr/bin/env python3
"""飞书智能机器人 - 长连接（WebSocket）/ Webhook 双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式必须由实例级 FEISHU_MODE 显式声明：webhook（HTTP 回调）/ ws（长连接）/ both。
未声明或取值无法识别时拒绝启动，代码不替运维选传输方式。
长连接出站 wss，无需公网入口，进程内最多一条；Webhook 模式监听本机 /lark，
由 nginx 反代，用端点 Encrypt Key 验签解密，报文 header.app_id 就是 bot_id。
bot 凭据文件只用于按 bot_id 取应用凭据，不保存传输绑定关系。

引用回复：飞书把被引用消息的原文放在 parent_id/root_id 指向的消息里，
不在本条 content.text 中。这里按 parent_id -> upper_message_id -> root_id
回退取到原消息 ID，反查正文后以 [Replying to: ...] 注入，AI 才看得到原文。

用法：python3 feishu_ws_server.py
"""
import json
import logging
import os
import sys
import threading
import time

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

import endpoints
from config import load_config, profile_allows_shell, resolve_profile_config
from deliver import deliver
from dedup import make_seen
from feishu_card import build_confirm_card, parse_card_action
from feishu_webhook import to_card_data, to_message_data, verify_inbound
from orchestrator import on_choice, respond
from receive import make_server

import logx

log = logging.getLogger("nopass.feishu")

CHANNEL = "飞书"
CHANNEL_KEY = "feishu"

cfg = {}
agent_name = ""
bot_id = ""
_lark_client = None
_clients_lock = threading.Lock()
_clients = {}

# 接入层自己防重投：报文 message_id 只在本渠道去重用，不上交编排层。
_seen = make_seen(lock=threading.Lock())


def _default_bot_id():
    return bot_id or (os.getenv("FEISHU_APP_ID", "") or "").strip()


def _client_for(bid):
    """按 bot_id 取发消息/拉引用用的应用 client；凭据来自 bot 配置或旧 env。"""
    bid = str(bid or "").strip()
    if not bid:
        return None
    with _clients_lock:
        cached = _clients.get(bid)
    if cached is not None:
        return cached
    app_cfg, _err = endpoints.find_app_credentials(CHANNEL_KEY, bid)
    if not app_cfg:
        return None
    app_id = str(app_cfg.get("FEISHU_APP_ID") or bid).strip()
    secret = str(app_cfg.get("FEISHU_APP_SECRET") or "").strip()
    if not (app_id and secret):
        return None
    client = (
        lark.Client.builder()
        .app_id(app_id)
        .app_secret(secret)
        .build()
    )
    with _clients_lock:
        _clients[bid] = client
    return client


def send_text(chat_id, text, bot_id=None):
    """用指定机器人身份往会话发一条文本。返回是否送达。"""
    bid = bot_id or _default_bot_id()
    ok, detail = deliver(CHANNEL, chat_id, text, bot_id=bid)
    if not ok:
        logx.log_event("feishu_send_failed", level="warning", message=f"[飞书] 发送失败({bid}): {detail}")
    return ok


def _send_card(chat_id, card_json, bot_id=None):
    """用指定机器人身份发一条交互卡片。失败只记日志。"""
    bid = bot_id or _default_bot_id()
    started = time.time()
    ok = False
    et = ""
    detail = ""
    try:
        client = _client_for(bid)
        if client is None:
            et = "ClientUnavailable"
            detail = "客户端未初始化"
            logx.log_event("feishu_card_client_uninitialized", level="warning", message=f"[飞书] 发卡片失败：客户端未初始化({bid})")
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
            resp = client.im.v1.message.create(req)
            if not resp.success():
                et = "FeishuCardError"
                detail = f"code={resp.code} msg={resp.msg}"
                logx.log_event(
                    "feishu_card_send_failed", level="warning",
                    message=f"[飞书] 发卡片失败({bid}): code={resp.code} msg={resp.msg}")
            else:
                ok = True
        except Exception as exc:
            et = logx.error_type(exc)
            detail = logx.safe_error(exc)
            logx.log_event("feishu_card_send_exception", level="warning", message=f"[飞书] 发卡片异常({bid}): {exc}")
    finally:
        logx.log_event(
            "outbound_result", channel=CHANNEL_KEY,
            chat_id_fp=logx.fp(chat_id), bot_id_fp=logx.fp(bid),
            transport="http", ok=bool(ok), fallback=False,
            elapsed_ms=int((time.time() - started) * 1000),
            error_type=et, error=logx.safe_text(detail) if detail else "",
        )


def run_actions(chat_id, actions, sender="", bot_id=None):
    """执行编排层的动作：text 直发；confirm 渲染成交互卡片；menu 尚未实现。"""
    bid = bot_id or _default_bot_id()
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            if not action.get("text"):
                continue        # 内容已流式推完，编排层会返回空文本动作
            send_text(chat_id, action["text"], bid)
        elif kind == "confirm":
            _send_card(chat_id, build_confirm_card(action), bid)
        else:
            logx.log_event("feishu_unsupported_action", level="info", message=f"[飞书] 暂不支持的动作：{kind}")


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


def _fetch_message_text(message_id, bot_id=None):
    """按 message_id 拉原消息正文；失败返回空串，绝不影响主流程。"""
    bid = bot_id or _default_bot_id()
    client = _client_for(bid)
    if not message_id or client is None:
        return ""
    try:
        req = GetMessageRequest.builder().message_id(message_id).build()
        resp = client.im.v1.message.get(req)
        data = getattr(resp, "data", None)
        items = getattr(data, "items", None) if data is not None else None
        if not items:
            return ""
        m = items[0]
        return _text_from_content(getattr(m, "msg_type", ""), getattr(m, "content", ""))
    except Exception as exc:
        logx.log_event("feishu_quote_fetch_failed", level="warning", message=f"[飞书] 取引用原消息失败({bid}): {exc}")
        return ""


def _handle_message_impl(data, bot_id=None):
    """解报文 -> 交给编排层 -> 执行动作。（在独立线程里跑）"""
    bid = bot_id or _default_bot_id()
    profile = ""
    try:
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        if message is None:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="invalid_event", reason="missing_message",
                bot_id_fp=logx.fp(bid),
            )
            return
        msg_id = getattr(message, "message_id", "") or ""
        chat_id = getattr(message, "chat_id", "") or ""
        sender_obj = getattr(event, "sender", None)
        sender = ""
        sender_type = ""
        if sender_obj is not None:
            sender_type = getattr(sender_obj, "sender_type", "") or ""
        sender_id = getattr(sender_obj, "sender_id", None)
        if sender_id is not None:
            sender = getattr(sender_id, "open_id", "") or ""
        msg_fp = logx.fp(msg_id)
        chat_fp = logx.fp(chat_id)
        sender_fp = logx.fp(sender)
        bot_fp = logx.fp(bid)
        if getattr(message, "message_type", "text") != "text":
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_text", reason="unsupported_type",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return

        try:
            content = json.loads(getattr(message, "content", "") or "{}")
        except Exception:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_text", reason="invalid_content",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        text = (content.get("text") or "").strip()

        # 群聊里 @机器人 会留下 "@_user_1" 这类占位，按 mentions 的 key 清掉
        for m in (getattr(message, "mentions", None) or []):
            key = getattr(m, "key", "") or ""
            if key:
                text = text.replace(key, "")
        text = text.strip()
        if not text:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_text", reason="empty_text",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return

        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="message",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
            response_url_present=False,
        )
        if not _seen.first_seen(f"{bid}:{msg_id}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return

        # 引用回复：原文不在本条正文里，反查后注入给编排层（编排层只收到拼好的文本）
        quoted = _fetch_message_text(_reply_target(message), bid)
        if quoted:
            text = f"[Replying to: {quoted}]\n{text}"

        if not chat_id:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_chat_id",
                platform_msg_id_fp=msg_fp, bot_id_fp=bot_fp,
            )
            return
        # 机器人/应用自己发的消息按协议忽略
        if sender_type and sender_type != "user":
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="invalid_event", reason="non_user_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        # 拿不到用户身份（含平台测试/探活流量）不进任何 profile，按协议直接结束
        if not sender:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bid, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return

        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
            result="accepted", reason="",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
        )
        actions = respond(text, {
            "cfg": pcfg, "profile": profile, "bot_id": bid,
            "mock": False, "channel": CHANNEL,
            "chat_id": chat_id, "sender": sender,
            "allow_shell": profile_allows_shell(pcfg),
            "trace_id": logx.current_trace_id(),
            # 长命令进度：走 deliver 而不是回复通道，后台线程调用才安全
            "notify": lambda line, cid=chat_id, b=bid: send_text(cid, line, b),
            # 本渠道已实现确认卡片渲染与回传，自报支持
            "confirm_supported": True,        })
        run_actions(chat_id, actions, sender, bid)
    except Exception as exc:
        logx.log_event(
            "error", channel=CHANNEL_KEY, profile=profile, stage="feishu_message",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )
        logx.log_event("feishu_message_handle_exception", level="warning", message=f"[飞书] 处理异常({bid}): {exc}")


def handle_message(data, bot_id=None, trace_id=None):
    tid = str(trace_id or "").strip() or logx.current_trace_id() or logx.new_trace_id()
    token = logx.bind_trace(tid)
    try:
        _handle_message_impl(data, bot_id)
    finally:
        logx.reset_trace(token)


def on_message(data, bot_id=None, trace_id=None):
    """事件回调：必须立刻返回，重活丢线程，否则阻塞 ws 心跳。"""
    current = str(trace_id or "").strip() or logx.current_trace_id()
    tid = current or logx.new_trace_id()
    if not current:
        logx.log_event(
            "inbound_received", trace_id=tid, channel=CHANNEL_KEY,
            method="websocket", path="message", body_bytes=0,
        )
    logx.spawn(handle_message, data, bot_id, tid, name="feishu-message").start()


def _card_ctx(data, bot_id=None):
    """从卡片回传里还原会话上下文，供编排层校验（会话与点的人都要对上）。"""
    bid = bot_id or _default_bot_id()
    event = getattr(data, "event", None)
    context = getattr(event, "context", None)
    operator = getattr(event, "operator", None)
    chat_id = (getattr(context, "open_chat_id", "") or "") if context is not None else ""
    sender = (getattr(operator, "open_id", "") or "") if operator is not None else ""
    if not sender:
        return None
    profile, pcfg = resolve_profile_config(CHANNEL_KEY, bid, sender)
    if not profile:
        return None
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bid,
        "mock": False, "channel": CHANNEL,
        "chat_id": chat_id, "sender": sender,
        "allow_shell": profile_allows_shell(pcfg),
        "trace_id": logx.current_trace_id(),
        "notify": lambda line, cid=chat_id, b=bid: send_text(cid, line, b),
        "confirm_supported": True,
    }


def _handle_card_action_impl(data, bot_id=None):
    """按钮回传的执行体：解析 pid -> on_choice 按需执行 -> 结果发文本。（独立线程）"""
    bid = bot_id or _default_bot_id()
    profile = ""
    try:
        pid, accept = parse_card_action(data)
        event = getattr(data, "event", None)
        context = getattr(event, "context", None) if event is not None else None
        operator = getattr(event, "operator", None) if event is not None else None
        chat_id = (getattr(context, "open_chat_id", "") or "") if context is not None else ""
        sender = (getattr(operator, "open_id", "") or "") if operator is not None else ""
        card_msg_id = (getattr(context, "open_message_id", "") or "") if context is not None else ""
        chat_fp = logx.fp(chat_id)
        sender_fp = logx.fp(sender)
        bot_fp = logx.fp(bid)
        if not pid:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="invalid_event", reason="missing_pid",
                platform_msg_id_fp=logx.fp(card_msg_id),
                chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        ctx = _card_ctx(data, bid)
        if not ctx:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=logx.fp(card_msg_id),
                chat_id_fp=chat_fp, sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return
        profile = ctx.get("profile", "")
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="card_action",
            platform_msg_id_fp=logx.fp(card_msg_id),
            chat_id_fp=chat_fp, sender_fp=sender_fp, bot_id_fp=bot_fp,
            response_url_present=False,
        )
        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
            result="accepted", reason="",
            platform_msg_id_fp=logx.fp(card_msg_id),
            chat_id_fp=chat_fp, sender_fp=sender_fp, bot_id_fp=bot_fp,
        )
        actions = on_choice(ctx, pid, accept)
        chat_id = ctx.get("chat_id", "")
        if chat_id:
            run_actions(chat_id, actions, ctx.get("sender", ""), bid)
    except Exception as exc:
        logx.log_event(
            "error", channel=CHANNEL_KEY, profile=profile, stage="feishu_card_action",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )
        logx.log_event("feishu_card_action_exception", level="warning", message=f"[飞书] 卡片回传处理异常({bid}): {exc}")


def _handle_card_action(data, bot_id=None, trace_id=None):
    tid = str(trace_id or "").strip() or logx.current_trace_id() or logx.new_trace_id()
    token = logx.bind_trace(tid)
    try:
        _handle_card_action_impl(data, bot_id)
    finally:
        logx.reset_trace(token)


def on_card_action(data, bot_id=None):
    """card.action.trigger 回调：立刻回 toast，重活丢线程。"""
    current = logx.current_trace_id()
    tid = current or logx.new_trace_id()
    if not current:
        logx.log_event(
            "inbound_received", trace_id=tid, channel=CHANNEL_KEY,
            method="websocket", path="card_action", body_bytes=0,
        )
    logx.spawn(_handle_card_action, data, bot_id, tid,
               name="feishu-card").start()
    return P2CardActionTriggerResponse(
        {"toast": {"type": "info", "content": "已收到"}}
    )


class _LocalManager:
    def names(self):
        return ["feishu"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def _process_http_event_impl(event):
    """处理一条已验签的 HTTP 回调事件。未知 bot_id 不在这里拒绝。"""
    try:
        kind = event.get("kind")
        payload = event.get("payload") or {}
        bid = event.get("bot_id") or ""
        if kind == "message":
            on_message(to_message_data(payload), bid)
        elif kind == "card_action":
            logx.spawn(_handle_card_action, to_card_data(payload), bid,
                       logx.current_trace_id() or logx.new_trace_id(),
                       name="feishu-card").start()
    except Exception as exc:
        logx.log_event(
            "error", channel=CHANNEL_KEY, stage="feishu_webhook",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )
        logx.log_event("feishu_http_event_exception", level="warning", message=f"[飞书 webhook] 处理异常: {exc}")


def _process_http_event(event):
    tid = (str(event.get("trace_id") or "").strip()
           or logx.current_trace_id() or logx.new_trace_id())
    token = logx.bind_trace(tid)
    try:
        _process_http_event_impl(event)
    finally:
        logx.reset_trace(token)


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
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("ws", "websocket", "long", "long-connection", "长连接"):
        return "ws"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def _load_runtime():
    """实例级模式和长连接凭据；不读 bot 文件里的 MODE。

    """
    mode = _resolve_mode(os.getenv("FEISHU_MODE", ""))
    if not mode:
        raise RuntimeError(
            "未设置或无法识别的 FEISHU_MODE：请在 /etc/nopass-agent/env "
            "显式声明 webhook / ws / both")
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if mode in ("ws", "both") and not (app_id and app_secret):
        raise RuntimeError(
            "飞书开启长连接但缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
    if mode in ("webhook", "both"):
        if not os.getenv("FEISHU_ENCRYPT_KEY", "").strip():
            raise RuntimeError(
                "飞书开启 Webhook 但缺少 FEISHU_ENCRYPT_KEY；"
                "如需长连接请在 /etc/nopass-agent/env 显式设置 FEISHU_MODE=ws")
    return mode, app_id


def main():
    global cfg, agent_name, bot_id, _lark_client
    load_dotenv("/etc/nopass-agent/env")
    logx.setup()

    try:
        mode, ws_app_id = _load_runtime()
    except RuntimeError as exc:
        logx.log_event("feishu_runtime_invalid", level="warning", message=f"{exc}，无法启动飞书连接器。")
        return 1
    bot_id = ws_app_id
    _lark_client = _client_for(ws_app_id) if ws_app_id else None

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        logx.log_event("plugin_init_failed", level="warning", message=f"[插件] 初始化失败：{exc}")
    agent_name = os.getenv("AI_NAME", "").strip()

    need_webhook = mode in ("webhook", "both")
    need_ws = mode in ("ws", "both")
    webhook_host = "127.0.0.1"
    webhook_port = 9001
    if need_webhook:
        webhook_host = (
            os.getenv("FEISHU_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
        )
        try:
            webhook_port = int(os.getenv("FEISHU_WEBHOOK_PORT", "9001") or "9001")
        except ValueError:
            logx.log_event("feishu_webhook_port_invalid", level="warning", message="FEISHU_WEBHOOK_PORT 不是合法端口。")
            return 1

    if need_ws:
        app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(
                lambda data: on_message(data, ws_app_id))
            .register_p2_card_action_trigger(
                lambda data: on_card_action(data, ws_app_id))
            .build()
        )
        ws_client = lark.ws.Client(
            ws_app_id,
            app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )

        def _run_ws():
            logx.log_event("feishu_ws_starting", message=f"飞书长连接启动中… app_id={ws_app_id}")
            try:
                ws_client.start()
            except Exception as exc:
                logx.log_event("feishu_ws_thread_exception", level="warning", message=f"[飞书] 长连接线程异常({ws_app_id}): {exc}")

        logx.spawn(_run_ws, name=f"feishu-ws-{ws_app_id}").start()

    if not need_webhook:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        return 0

    server = make_webhook_server(webhook_host, webhook_port, _process_http_event)
    logx.log_event(
        "feishu_webhook_started",
        message=f"飞书 Webhook 启动中 {webhook_host}:{webhook_port} path=/lark "
                f"mode={mode}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
