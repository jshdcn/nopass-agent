#!/usr/bin/env python3
"""钉钉智能机器人 - Stream 长连接 / HTTP 回调双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式必须由实例级 DINGTALK_MODE 显式声明：webhook（HTTP 回调）/ stream（长连接）/ both。
未声明或取值无法识别时拒绝启动，代码不替运维选传输方式。
HTTP 回调由统一 receive 入口按 /dingtalk 收口，本进程只监听本机内部回调端口。
进程内最多一条 Stream 连接；Webhook 用端点签名密钥验签，报文 robotCode 即 bot_id。
bot 凭据文件只用于按 bot_id 取应用凭据，不保存传输绑定关系。

凭据（.env）：
  DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET   钉钉开放平台应用凭据
  AI_BASE_URL / AI_MODEL / AI_API_KEY            聊天模型配置
  AI_NAME                                        机器人自称（可选）

注意：钉钉 Stream 允许多客户端同时连接同一机器人，消息按轮询分发。
      因此本进程上线前，Hermes 侧的钉钉渠道必须已下线，否则消息会被分流。

用法：python3 dingtalk_stream_server.py
"""
import asyncio
import os
import logging
import sys
import threading
import time

from dotenv import load_dotenv
import dingtalk_stream
from dingtalk_stream import AckMessage

from config import load_config, profile_allows_shell, resolve_profile_config
from deliver import deliver
from dedup import make_seen
from dingtalk_webhook import verify_inbound
from orchestrator import respond, texts
from receive import make_server

import logx

log = logging.getLogger("nopass.dingtalk")

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"
CALLBACK_PATH = "/dingtalk"

# 接入层自己防重投：长连接断线重连 / 上游超时重试会把同一条消息再推一遍。
# 报文标识（msgId）只在本渠道内去重用，不上交给编排层。
_seen = make_seen(lock=threading.Lock())


def send_text(chat_id, text, bot_id=None):
    """主动发一条文本。进度回报在后台线程里跑，只能走这条路。

    bot_id 是机器人域标识（钉钉 robotCode），不再拿应用 client_id 兜底。
    """
    bid = str(bot_id or "").strip()
    ok, detail = deliver(CHANNEL, chat_id, text, bot_id=bid)
    return ok


class BotHandler(dingtalk_stream.ChatbotHandler):
    async def process(self, callback):
        token = logx.bind_trace(logx.new_trace_id())
        try:
            logx.log_event(
                "inbound_received", channel=CHANNEL_KEY,
                method="stream", path="message", body_bytes=0,
            )
            try:
                return await self._process(callback)
            except Exception as exc:
                logx.log_event(
                    "error", channel=CHANNEL_KEY, stage="dingtalk_stream",
                    error_type=logx.error_type(exc), error=logx.safe_error(exc),
                )
                raise
        finally:
            logx.reset_trace(token)

    async def _process(self, callback):
        incoming = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
        # 机器人身份只从平台报文里的 robotCode 取；client_id 属于端点域。
        data = callback.data if isinstance(callback.data, dict) else {}
        bot_id = str(data.get("robotCode") or data.get("robot_code") or "").strip()
        bot_fp = logx.fp(bot_id)
        if not bot_id:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_bot_id",
            )
            return AckMessage.STATUS_OK, "OK"

        text = ""
        if getattr(incoming, "text", None) is not None:
            text = (incoming.text.content or "").strip()
        msg_id = getattr(incoming, "message_id", "") or ""
        msg_fp = logx.fp(msg_id)
        if not text:
            # 非文本消息（图片/文件等）暂不处理，直接确认，避免钉钉重推
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_text", reason="empty_text",
                platform_msg_id_fp=msg_fp, bot_id_fp=bot_fp,
            )
            return AckMessage.STATUS_OK, "OK"

        # senderStaffId 只在一个企业内唯一：同一个机器人可被多个企业安装，
        # 所以映射 uid 用 <senderCorpId>:<senderStaffId> 组合，不能只用 staffId；
        # sender_id 是钉钉加密的机器人侧标识（$:LWCP_v1:$...），不是同一值域，
        # 也不拿来兜底。拿不到企业或员工身份（含平台测试/探活流量）不进任何 profile。
        corp_id = (getattr(incoming, "sender_corp_id", "") or "").strip()
        staff_id = (getattr(incoming, "sender_staff_id", "") or "").strip()
        sender = f"{corp_id}:{staff_id}" if (corp_id and staff_id) else ""
        conv_id = incoming.conversation_id or sender
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="message",
            platform_msg_id_fp=msg_fp, chat_id_fp=logx.fp(conv_id),
            sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
            response_url_present=False,
        )
        if not _seen.first_seen(f"{bot_id}:{msg_id}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=logx.fp(conv_id),
                bot_id_fp=bot_fp,
            )
            return AckMessage.STATUS_OK, "OK"
        if not sender:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=logx.fp(conv_id),
                bot_id_fp=bot_fp,
            )
            return AckMessage.STATUS_OK, "OK"
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=logx.fp(conv_id),
                sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
            )
            return AckMessage.STATUS_OK, "OK"

        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
            result="accepted", reason="",
            platform_msg_id_fp=msg_fp, chat_id_fp=logx.fp(conv_id),
            sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
        )

        # 引用原文：本期钉钉不支持。真机报文只带被引用消息的 originalMsgId，
        # 不带正文；机器人开放平台也没有按消息 ID 拉正文的接口，本地消息 ID
        # 索引未实现。取不到原文时不猜内容，reply_text 留空走普通消息。
        reply_text = ""

        # respond() 内部同步调模型（requests），丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, text, {
            "cfg": pcfg, "profile": profile, "bot_id": bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": conv_id,
            "sender": sender, "corp_id": corp_id, "user_id": staff_id,
            "allow_shell": profile_allows_shell(pcfg),
            "trace_id": logx.current_trace_id(),
            "reply_text": reply_text,
            # 进度回报只能走 deliver：后台线程拿不到 session_webhook
            "notify": lambda line, b=bot_id: send_text(
                getattr(incoming, "sender_id", "") or conv_id, line, b),
            # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
            "confirm_supported": False,
        })

        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            logx.log_event("outbound_action", channel=CHANNEL_KEY, result="skipped", reason="unsupported_action", level="info", message="[钉钉] 有未支持的动作，已跳过")
        if out:
            # 走 session_webhook 直接回复，无需 access_token，最省事
            started = time.time()
            try:
                self.reply_text(out, incoming)
            except Exception as exc:
                logx.log_event(
                    "outbound_result", channel=CHANNEL_KEY,
                    chat_id_fp=logx.fp(conv_id), bot_id_fp=bot_fp,
                    transport="websocket", ok=False, fallback=False,
                    elapsed_ms=int((time.time() - started) * 1000),
                    error_type=logx.error_type(exc), error=logx.safe_error(exc),
                )
                raise
            logx.log_event(
                "outbound_result", channel=CHANNEL_KEY,
                chat_id_fp=logx.fp(conv_id), bot_id_fp=bot_fp,
                transport="websocket", ok=True, fallback=False,
                elapsed_ms=int((time.time() - started) * 1000),
                error_type="", error="",
            )
        return AckMessage.STATUS_OK, "OK"


def _process_http_event_impl(event):
    """处理一条已验签的 HTTP 回调消息；在独立线程里跑。"""
    try:
        text = (event.get("text") or "").strip()
        sender = (event.get("sender") or "").strip()
        chat_id = (event.get("chat_id") or "").strip()
        bot_id = (event.get("bot_id") or "").strip()
        msg_id = event.get("dedup_key") or ""
        chat_fp = logx.fp(chat_id)
        bot_fp = logx.fp(bot_id)
        msg_fp = logx.fp(msg_id)
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="message",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
            response_url_present=False,
        )
        if not (text and sender and chat_id):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_fields",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        if not _seen.first_seen(f"{bot_id}:{msg_id}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
            )
            return
        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
            result="accepted", reason="",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=logx.fp(sender), bot_id_fp=bot_fp,
        )
        actions = respond(text, {
            "cfg": pcfg, "profile": profile, "bot_id": bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": chat_id,
            "sender": sender,
            "corp_id": event.get("corp_id") or "",
            "user_id": event.get("user_id") or "",
            "allow_shell": profile_allows_shell(pcfg),
            "trace_id": logx.current_trace_id(),
            "reply_text": event.get("reply_text") or "",
            # HTTP 回调没有 session_webhook，回复与进度都走 deliver
            "notify": lambda line, b=bot_id: send_text(chat_id, line, b),
            "confirm_supported": False,
        })
        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            logx.log_event("outbound_action", channel=CHANNEL_KEY, result="skipped", reason="unsupported_action", level="info", message="[钉钉] 有未支持的动作，已跳过")
        if out:
            send_text(chat_id, out, bot_id)
    except Exception as exc:
        logx.log_event(
            "error", channel=CHANNEL_KEY, stage="dingtalk_http",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )


def _process_http_event(event):
    tid = (str(event.get("trace_id") or "").strip()
           or logx.current_trace_id() or logx.new_trace_id())
    token = logx.bind_trace(tid)
    try:
        _process_http_event_impl(event)
    finally:
        logx.reset_trace(token)


class _LocalManager:
    def names(self):
        return ["dingtalk"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def make_webhook_server(host="127.0.0.1", port=9003, on_event=None):
    """本机内部回调端口：由统一 receive 按 /dingtalk 转发。"""
    def _dispatch(connector, event):
        if on_event is not None:
            on_event(event)

    return make_server(
        (host, port), _LocalManager(), _dispatch,
        {CALLBACK_PATH: "dingtalk"},
    )


def _resolve_mode(raw):
    value = (raw or "").strip().lower()
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("stream", "ws", "websocket", "long",
                 "long-connection", "长连接"):
        return "stream"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def _load_runtime():
    """实例级模式和长连接凭据；不读 bot 文件里的 MODE。

    """
    mode = _resolve_mode(os.getenv("DINGTALK_MODE", ""))
    if not mode:
        raise RuntimeError(
            "未设置或无法识别的 DINGTALK_MODE：请在 /etc/nopass-agent/env "
            "显式声明 webhook / stream / both")
    client_id = os.getenv("DINGTALK_CLIENT_ID", "").strip()
    client_secret = os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
    if mode in ("stream", "both") and not (client_id and client_secret):
        raise RuntimeError(
            "钉钉开启 Stream 但缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET")
    if mode in ("webhook", "both"):
        if not (os.getenv("DINGTALK_SIGN_SECRET", "").strip() or client_secret):
            raise RuntimeError(
                "钉钉开启 Webhook 但缺少 DINGTALK_SIGN_SECRET / "
                "DINGTALK_CLIENT_SECRET；如需 Stream 请显式设置 DINGTALK_MODE=stream")
    return mode, client_id


def main():
    load_dotenv("/etc/nopass-agent/env")
    logx.setup()
    try:
        mode, stream_client_id = _load_runtime()
    except RuntimeError as exc:
        logx.log_event("service_config", channel=CHANNEL_KEY, result="invalid", reason="runtime", error_type=logx.error_type(exc), level="warning", message=f"{exc}，无法启动钉钉连接器。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        logx.log_event("plugin_lifecycle", phase="init", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="warning", message=f"[插件] 初始化失败：{exc}")

    need_stream = mode in ("stream", "both")
    need_webhook = mode in ("webhook", "both")

    def _run_stream(client_id, client_secret):
        logx.log_event("service_lifecycle", channel=CHANNEL_KEY, transport="stream", state="starting", message=f"钉钉 Stream 客户端启动中… client_id={client_id}")
        try:
            credential = dingtalk_stream.Credential(client_id, client_secret)
            client = dingtalk_stream.DingTalkStreamClient(credential)
            client.register_callback_handler(
                dingtalk_stream.ChatbotMessage.TOPIC, BotHandler()
            )
            client.start_forever()
        except Exception as exc:
            logx.log_event("error", channel=CHANNEL_KEY, stage="dingtalk_stream_thread", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="warning", message=f"[钉钉] 长连接线程异常({client_id}): {exc}")

    if need_stream:
        secret = os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
        logx.spawn(
            _run_stream, stream_client_id, secret,
            name=f"dingtalk-stream-{stream_client_id}",
        ).start()

    if not need_webhook:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        return 0

    host = os.getenv("DINGTALK_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("DINGTALK_WEBHOOK_PORT", "9003") or "9003")
    except ValueError:
        logx.log_event("service_config", channel=CHANNEL_KEY, result="invalid", reason="port_invalid", level="warning", message="DINGTALK_WEBHOOK_PORT 不是合法端口。")
        return 1

    def _on_event(event):
        logx.spawn(_process_http_event, event, name="dingtalk-http").start()

    server = make_webhook_server(host, port, _on_event)
    logx.log_event("service_lifecycle", channel=CHANNEL_KEY, transport="webhook", state="started", mode=mode, message=f"钉钉 HTTP 回调启动中 {host}:{port} path=/dingtalk mode={mode}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
