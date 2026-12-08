#!/usr/bin/env python3
"""钉钉智能机器人 - Stream 模式（长连接）入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

与 wecom_aibot_server.py 同构：出站长连接，无需公网 IP / nginx / 回调加解密。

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

from dotenv import load_dotenv
import dingtalk_stream
from dingtalk_stream import AckMessage

from config import load_config
from orchestrator import respond, texts
from personal_agent import build_system_prompt

# 每个会话保留的最大对话轮数（防上下文无限膨胀）
MAX_HISTORY_TURNS = 20

CHANNEL = "钉钉"


class BotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(self, cfg, agent_name):
        super().__init__()
        self.cfg = cfg
        self.agent_name = agent_name
        self.ctx = {"cfg": cfg, "mock": False}
        # 每个会话独立的对话历史（conversation_id -> messages）
        self.histories = {}

    def session_history(self, conv_id, sender):
        if conv_id not in self.histories:
            self.histories[conv_id] = [{
                "role": "system",
                "content": build_system_prompt(
                    agent_name=self.agent_name, channel=CHANNEL, sender=sender
                ),
            }]
        return self.histories[conv_id]

    async def process(self, callback):
        incoming = dingtalk_stream.ChatbotMessage.from_dict(callback.data)

        text = ""
        if getattr(incoming, "text", None) is not None:
            text = (incoming.text.content or "").strip()
        if not text:
            # 非文本消息（图片/文件等）暂不处理，直接确认，避免钉钉重推
            return AckMessage.STATUS_OK, "OK"

        conv_id = incoming.conversation_id or incoming.sender_id or "default"
        sender = incoming.sender_nick or incoming.sender_id or ""

        history = self.session_history(conv_id, sender)
        # respond() 内部同步调模型（requests），丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, text, {
            **self.ctx, "channel": CHANNEL, "chat_id": conv_id,
            "sender": sender, "allow_shell": True,
        }, history)

        # 防膨胀：保留 system + 最近 N 轮
        keep = 1 + MAX_HISTORY_TURNS * 2
        if len(history) > keep:
            del history[1:len(history) - MAX_HISTORY_TURNS * 2]

        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            print("[钉钉] 有未支持的动作，已跳过", flush=True)
        if out:
            # 走 session_webhook 直接回复，无需 access_token，最省事
            self.reply_text(out, incoming)
        return AckMessage.STATUS_OK, "OK"


def main():
    load_dotenv("/etc/personal-agent/env")

    client_id = os.getenv("DINGTALK_CLIENT_ID", "").strip()
    client_secret = os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        print("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
    agent_name = os.getenv("AI_NAME", "").strip()

    credential = dingtalk_stream.Credential(client_id, client_secret)
    client = dingtalk_stream.DingTalkStreamClient(credential)
    client.register_callback_handler(
        dingtalk_stream.ChatbotMessage.TOPIC, BotHandler(cfg, agent_name)
    )

    print("钉钉 Stream 客户端启动中…", flush=True)
    client.start_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
