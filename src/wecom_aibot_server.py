#!/usr/bin/env python3
"""企业微信智能机器人 - 长连接（WebSocket）版入口。

与 wecom_server.py（回调 URL 版）的区别：
- 主动出站 wss://openws.work.weixin.qq.com，无需公网 IP、nginx、回调加解密。
- 消息明文传输（通道自带加密），无 Token/EncodingAESKey。
- 每个机器人同一时间只允许一条长连接；新连接会踢掉旧连接。

分流逻辑与 personal_agent 完全一致，两条通道严格分离：
  聊天：    用户输入 -> LLM -> 文本回复（无 tools，无执行能力）。
  超级命令：/sys 开头 -> 入口硬编码匹配 -> 直接执行，不进 LLM。

主动推送端点：
  企微 SDK 的 send_message 必须在已认证的连接上发帧，而机器人只允许一条长连接，
  cron 起的进程既拿不到这条连接、也不能自己再连一条（会把这台服务的连接踢掉）。
  所以本进程在 /var/lib/personal-agent/wecom.sock 上开一个极小的本地端点，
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

from config import load_config
from personal_agent import build_system_prompt, chat, match_command

# 每个会话保留的最大对话轮数（防上下文无限膨胀）
MAX_HISTORY_TURNS = 20

# 渠道标识由各 adapter 自己声明（以后飞书 adapter 传「飞书」，微信 adapter 传「微信」）
CHANNEL = "企业微信"

# 给 deliver() 用的本地推送端点
PUSH_SOCK = "/var/lib/personal-agent/wecom.sock"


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
    load_dotenv("/etc/personal-agent/env")
    bot_id = os.getenv("WECHAT_BOT_ID", "")
    secret = os.getenv("WECHAT_BOT_SECRET", "")
    if not (bot_id and secret):
        print("缺少 WECHAT_BOT_ID / WECHAT_BOT_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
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

    # 每个会话独立的对话历史（chat_id -> messages）
    histories = {}

    def session_history(chat_id, sender):
        if chat_id not in histories:
            histories[chat_id] = [{
                "role": "system",
                "content": build_system_prompt(agent_name=agent_name, channel=CHANNEL),
            }]
        return histories[chat_id]

    @ws_client.on("authenticated")
    def on_authenticated():
        print("已连接企业微信（长连接认证成功）。")

    @ws_client.on("disconnected")
    def on_disconnected(reason):
        print(f"连接断开：{reason}（将自动重连）")

    @ws_client.on("event.enter_chat")
    async def on_enter_chat(frame):
        who = f"我是「{agent_name}」，" if agent_name else ""
        await ws_client.reply_welcome(frame, {
            "msgtype": "text",
            "text": {"content": f"你好，{who}一个通用聊天助手，随便聊。输入 /sys help 可查看系统命令。"},
        })

    @ws_client.on("message.text")
    async def on_text(frame):
        body = frame.get("body", {})
        content = (body.get("text", {}) or {}).get("content", "") or ""
        content = content.strip()
        if not content:
            return
        chat_id = ((body.get("chatinfo", {}) or {}).get("chat_id")
                   or body.get("chatid")
                   or (body.get("from", {}) or {}).get("userid")
                   or "default")
        sender = (body.get("from", {}) or {}).get("userid", "")

        # 先硬编码匹配超级命令：命中绝不进 LLM。
        out = match_command(content, {**ctx, "channel": CHANNEL, "chat_id": chat_id, "sender": sender, "allow_shell": True})
        if out is None:
            history = session_history(chat_id, sender)
            history.append({"role": "user", "content": content})
            out = await asyncio.to_thread(chat, history, cfg, False)
            history.append({"role": "assistant", "content": out})
            # 防膨胀：保留 system + 最近 N 轮
            keep = 1 + MAX_HISTORY_TURNS * 2
            if len(history) > keep:
                del history[1:len(history) - MAX_HISTORY_TURNS * 2]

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
