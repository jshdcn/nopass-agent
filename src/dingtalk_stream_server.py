#!/usr/bin/env python3
"""钉钉智能机器人 - Stream 长连接 / HTTP 回调双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式由 DINGTALK_MODE 选择：stream（默认长连接）/ webhook（HTTP 回调）/ both。
HTTP 回调由统一 receive 入口按 /dingtalk 收口，本进程只监听本机内部回调端口。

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
import sys
import threading

from dotenv import load_dotenv
import dingtalk_stream
from dingtalk_stream import AckMessage

from config import load_config, profile_allows_shell, resolve_profile_config
from deliver import deliver
from dedup import make_seen
from dingtalk_webhook import verify_inbound
from orchestrator import respond, texts
from receive import make_server

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"
CALLBACK_PATH = "/dingtalk"

# 接入层自己防重投：长连接断线重连 / 上游超时重试会把同一条消息再推一遍。
# 报文标识（msgId）只在本渠道内去重用，不上交给编排层。
_seen = make_seen(lock=threading.Lock())


def send_text(chat_id, text):
    """主动发一条文本。进度回报在后台线程里跑，只能走这条路。

    返回是否送达：编排层靠它统计拒收，失败不能只吞进日志。
    """
    ok, detail = deliver(CHANNEL, chat_id, text)
    if not ok:
        print(f"[钉钉] 发送失败: {detail}", flush=True)
    return ok


class BotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(self, bot_id):
        super().__init__()
        self.bot_id = bot_id

    async def process(self, callback):
        incoming = dingtalk_stream.ChatbotMessage.from_dict(callback.data)

        text = ""
        if getattr(incoming, "text", None) is not None:
            text = (incoming.text.content or "").strip()
        if not text:
            # 非文本消息（图片/文件等）暂不处理，直接确认，避免钉钉重推
            return AckMessage.STATUS_OK, "OK"

        msg_id = getattr(incoming, "message_id", "") or ""
        if not _seen.first_seen(msg_id):
            return AckMessage.STATUS_OK, "OK"

        # senderStaffId 只在一个企业内唯一：同一个机器人可被多个企业安装，
        # 所以映射 uid 用 <senderCorpId>:<senderStaffId> 组合，不能只用 staffId；
        # sender_id 是钉钉加密的机器人侧标识（$:LWCP_v1:$...），不是同一值域，
        # 也不拿来兜底。拿不到企业或员工身份（含平台测试/探活流量）不进任何 profile。
        corp_id = (getattr(incoming, "sender_corp_id", "") or "").strip()
        staff_id = (getattr(incoming, "sender_staff_id", "") or "").strip()
        if not (corp_id and staff_id):
            return AckMessage.STATUS_OK, "OK"
        sender = f"{corp_id}:{staff_id}"
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, self.bot_id, sender)
        if not profile:
            return AckMessage.STATUS_OK, "OK"

        conv_id = incoming.conversation_id or sender

        # 引用原文：本期钉钉不支持。真机报文只带被引用消息的 originalMsgId，
        # 不带正文；机器人开放平台也没有按消息 ID 拉正文的接口，本地消息 ID
        # 索引未实现。取不到原文时不猜内容，reply_text 留空走普通消息。
        reply_text = ""

        # respond() 内部同步调模型（requests），丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, text, {
            "cfg": pcfg, "profile": profile, "bot_id": self.bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": conv_id,
            "sender": sender, "allow_shell": profile_allows_shell(pcfg),
            "reply_text": reply_text,
            # 进度回报只能走 deliver：后台线程拿不到 session_webhook
            "notify": lambda line: send_text(
                getattr(incoming, "sender_id", "") or conv_id, line),
            # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
            "confirm_supported": False,
        })

        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            print("[钉钉] 有未支持的动作，已跳过", flush=True)
        if out:
            # 走 session_webhook 直接回复，无需 access_token，最省事
            self.reply_text(out, incoming)
        return AckMessage.STATUS_OK, "OK"


def _process_http_event(event):
    """处理一条已验签的 HTTP 回调消息；在独立线程里跑。"""
    try:
        text = (event.get("text") or "").strip()
        sender = (event.get("sender") or "").strip()
        chat_id = (event.get("chat_id") or "").strip()
        if not (text and sender and chat_id):
            return
        msg_id = event.get("dedup_key") or ""
        if not _seen.first_seen(msg_id):
            return
        bot_id = event.get("bot_id") or os.getenv("DINGTALK_CLIENT_ID", "").strip()
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return
        actions = respond(text, {
            "cfg": pcfg, "profile": profile, "bot_id": bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": chat_id,
            "sender": sender, "allow_shell": profile_allows_shell(pcfg),
            "reply_text": event.get("reply_text") or "",
            # HTTP 回调没有 session_webhook，回复与进度都走 deliver
            "notify": lambda line: send_text(chat_id, line),
            "confirm_supported": False,
        })
        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            print("[钉钉] 有未支持的动作，已跳过", flush=True)
        if out:
            send_text(chat_id, out)
    except Exception as exc:
        print(f"[钉钉 HTTP] 处理异常: {exc}", flush=True)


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
    if value in ("", "stream", "ws", "websocket", "long",
                 "long-connection", "长连接"):
        return "stream"
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def main():
    load_dotenv("/etc/nopass-agent/env")

    client_id = os.getenv("DINGTALK_CLIENT_ID", "").strip()
    client_secret = os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        print("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET，无法启动钉钉连接器。")
        return 1

    mode = _resolve_mode(os.getenv("DINGTALK_MODE", "stream"))
    if not mode:
        print("DINGTALK_MODE 只支持 stream / webhook / both。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)

    if mode == "stream":
        credential = dingtalk_stream.Credential(client_id, client_secret)
        client = dingtalk_stream.DingTalkStreamClient(credential)
        client.register_callback_handler(
            dingtalk_stream.ChatbotMessage.TOPIC, BotHandler(client_id)
        )
        print("钉钉 Stream 客户端启动中…", flush=True)
        client.start_forever()
        return 0

    if mode == "both":
        def _run_stream():
            print("钉钉 Stream 客户端启动中…", flush=True)
            try:
                credential = dingtalk_stream.Credential(client_id, client_secret)
                client = dingtalk_stream.DingTalkStreamClient(credential)
                client.register_callback_handler(
                    dingtalk_stream.ChatbotMessage.TOPIC, BotHandler(client_id)
                )
                client.start_forever()
            except Exception as exc:
                print(f"[钉钉] 长连接线程异常: {exc}", flush=True)

        threading.Thread(target=_run_stream, name="dingtalk-stream",
                         daemon=True).start()

    host = os.getenv("DINGTALK_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("DINGTALK_WEBHOOK_PORT", "9003") or "9003")
    except ValueError:
        print("DINGTALK_WEBHOOK_PORT 不是合法端口。")
        return 1

    def _on_event(event):
        threading.Thread(target=_process_http_event, args=(event,),
                         daemon=True).start()

    server = make_webhook_server(host, port, _on_event)
    print(f"钉钉 HTTP 回调启动中 {host}:{port} path=/dingtalk mode={mode}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
