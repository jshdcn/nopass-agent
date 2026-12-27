#!/usr/bin/env python3
"""企业微信智能机器人 - 长连接（WebSocket）版入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

与 wecom_server.py（回调 URL 版）的区别：
- 主动出站 wss://openws.work.weixin.qq.com，无需公网 IP、nginx、回调加解密。
- 消息明文传输（通道自带加密），无 Token/EncodingAESKey。
- 每个机器人同一时间只允许一条长连接；新连接会踢掉旧连接。

主动推送端点：
  企微 SDK 的 send_message 必须在已认证的连接上发帧，而机器人只允许一条长连接，
  cron 起的进程既拿不到这条连接、也不能自己再连一条（会把这台服务的连接踢掉）。
  所以本进程在 /var/lib/nopass-agent/wecom.sock 上开一个极小的本地端点，
  由 deliver() 把「会话 ID + 文本」递进来，这里转成长连接上的帧发出去。

凭据（.env）：
  WECHAT_BOT_ID / WECHAT_BOT_SECRET   长连接专用（Secret 与回调版 Token/AESKey 不同）
  AI_BASE_URL / AI_MODEL / AI_API_KEY 聊天模型配置

用法：python3 wecom_aibot_server.py
"""
import asyncio
import json
import os

from dotenv import load_dotenv
from aibot import WSClient, WSClientOptions, generate_req_id

from config import load_config, profile_allows_shell, resolve_profile_config
from dedup import make_seen
from orchestrator import respond, texts

# 渠道标识由各 adapter 自己声明（以后飞书 adapter 传「飞书」，微信 adapter 传「微信」）
CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"

# 接入层自己防重投：body.msgid 是本次回调的唯一排重标志，只在本渠道去重用，
# 不上交编排层；headers.req_id 只用于回复时透传关联请求，不参与判重。
_seen = make_seen()

# 给 deliver() 用的本地推送端点
PUSH_SOCK = "/var/lib/nopass-agent/wecom.sock"


async def _handle_push(reader, writer, client):
    """一次请求：一行 JSON 进，一行 JSON 出。"""
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=15)
        data = json.loads(line.decode() or "{}")
        chatid = data.get("chatid", "")
        text = data.get("text", "")
        if not (chatid and text):
            raise ValueError("缺少 chatid 或 text")
        await client.send_message(
            chatid, {"msgtype": "markdown", "markdown": {"content": text}}
        )
        reply = {"ok": True}
    except Exception as exc:
        reply = {"ok": False, "error": str(exc)}
    try:
        writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()


async def start_push_server(client):
    os.makedirs(os.path.dirname(PUSH_SOCK), exist_ok=True)
    try:
        os.unlink(PUSH_SOCK)
    except FileNotFoundError:
        pass
    server = await asyncio.start_unix_server(
        lambda r, w: _handle_push(r, w, client), path=PUSH_SOCK
    )
    os.chmod(PUSH_SOCK, 0o600)
    print(f"主动推送端点就绪：{PUSH_SOCK}", flush=True)
    return server


def main():
    load_dotenv("/etc/nopass-agent/env")
    bot_id = os.getenv("WECHAT_BOT_ID", "")
    secret = os.getenv("WECHAT_BOT_SECRET", "")
    if not (bot_id and secret):
        print("缺少 WECHAT_BOT_ID / WECHAT_BOT_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)
    ctx = {"cfg": cfg, "mock": False}

    # 名字由配置注入（企微报文不含机器人名；AI_NAME 为空则不自我介绍名字）
    agent_name = os.getenv("AI_NAME", "").strip()

    ws_client = WSClient(
        WSClientOptions(
            bot_id=bot_id,
            secret=secret,
            max_reconnect_attempts=-1,  # 常驻：无限重连
        )
    )

    @ws_client.on("authenticated")
    def on_authenticated():
        print("已连接企业微信（长连接认证成功）。")

    @ws_client.on("disconnected")
    def on_disconnected(reason):
        print(f"连接断开：{reason}（将自动重连）")

    @ws_client.on("event.enter_chat")
    async def on_enter_chat(frame):
        body = frame.get("body", {}) or {}
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        profile, pcfg = (resolve_profile_config(CHANNEL_KEY, bot_id, sender)
                         if sender else ("", {}))
        name = (pcfg.get("AI_NAME") or agent_name or "").strip()
        who = f"我是「{name}」，" if name else ""
        # 没映射或当前 profile 没开 allow_shell 时不提 /sys 通道
        hint = ("输入 /sys help 可查看系统命令。"
                if profile and profile_allows_shell(pcfg) else "")
        await ws_client.reply_welcome(frame, {
            "msgtype": "text",
            "text": {"content": f"你好，{who}一个通用聊天助手，随便聊。{hint}"},
        })

    @ws_client.on("message.text")
    async def on_text(frame):
        body = frame.get("body", {})
        content = (body.get("text", {}) or {}).get("content", "") or ""
        content = content.strip()
        if not content:
            return
        # body.msgid 是本次回调唯一排重标志；重复投递直接回，不进编排层
        msgid = str(body.get("msgid") or "")
        if not _seen.first_seen(msgid):
            return
        # 只做单聊：会话 ID 就是对方 userid，与 deliver 的推送口径一致
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        # 拿不到用户身份（含平台测试/探活流量）不进任何 profile，按协议直接结束
        if not sender:
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return
        chat_id = sender

        # 引用消息：quote 内嵌被引用正文（文本优先）；无正文时不猜内容，不传 ID
        quote = body.get("quote", {}) or {}
        reply_text = ""
        quote_text = quote.get("text", {}) or {}
        if isinstance(quote_text, dict):
            reply_text = (quote_text.get("content") or "").strip()

        # 进度回报：编排层的心跳跑在别的线程，必须回到本事件循环再发帧
        loop_now = asyncio.get_running_loop()

        def notify(line):
            """把一条进度消息丢回事件循环发送，并等待结果。

            必须取结果：Future 一丢，发不出去也没人知道，编排层会把拒收
            统计成 0。调用方都在非事件循环线程，所以可以安全等待。
            """
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    ws_client.send_message(
                        chat_id, {"msgtype": "markdown", "markdown": {"content": line}}
                    ),
                    loop_now,
                )
                fut.result(timeout=30)
                return True
            except Exception as exc:
                print(f"[企业微信] 进度发送失败: {exc}", flush=True)
                return False

        # respond() 内部同步调模型，丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, content, {
            "cfg": pcfg, "profile": profile, "bot_id": bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": chat_id,
            "sender": sender, "allow_shell": profile_allows_shell(pcfg),
            "reply_text": reply_text,
            "notify": notify,
            # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
            "confirm_supported": False,
        })

        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            print("[企业微信] 有未支持的动作，已跳过", flush=True)
        if not out:
            return
        # 长连接上游按 req_id 流式回复，整段一次发完
        await ws_client.reply_stream(frame, generate_req_id("stream"), out, True)

    # 自己管事件循环：SDK 的 run() 不方便在同一条 loop 上再挂一个本地服务
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(ws_client.connect())
        loop.run_until_complete(start_push_server(ws_client))
        loop.run_forever()
    except KeyboardInterrupt:
        ws_client.disconnect()
    finally:
        try:
            os.unlink(PUSH_SOCK)
        except OSError:
            pass
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
