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

import dingtalk_card
from config import load_config
from deliver import deliver
from dedup import make_seen
from orchestrator import on_choice, respond

CHANNEL = "钉钉"

# 接入层自己防重投：长连接断线重连 / 上游超时重试会把同一条消息再推一遍。
# 报文标识（msgId）只在本渠道内去重用，不上交给编排层。
_seen = make_seen()


def send_text(chat_id, text):
    """主动发一条文本。进度回报在后台线程里跑，只能走这条路。

    返回是否送达：编排层靠它统计拒收，失败不能只吞进日志。
    """
    ok, detail = deliver(CHANNEL, chat_id, text)
    if not ok:
        print(f"[钉钉] 发送失败: {detail}", flush=True)
    return ok


class BotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(self, cfg, agent_name):
        super().__init__()
        self.cfg = cfg
        self.agent_name = agent_name
        self.ctx = {"cfg": cfg, "mock": False}

    def run_actions(self, incoming, actions):
        """执行编排层动作：text 直发；confirm 渲染成确认卡片。"""
        for action in actions:
            kind = action.get("type")
            if kind == "text":
                if action.get("text"):
                    self.reply_text(action["text"], incoming)
            elif kind == "confirm":
                self.reply_card(dingtalk_card.build_confirm_card(action), incoming)
            else:
                print(f"[钉钉] 暂不支持的动作：{kind}", flush=True)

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

        # 单聊按 staffId 投递（deliver 的 oToMessages 按 userid 发）；回调报文只
        # 带 userId，不携带会话 id，所以 ctx 的会话标识与发送人都用这个稳定 id。
        user_id = incoming.sender_staff_id or incoming.sender_id or "default"

        # 被引用消息：SDK 未映射引用字段，回原始报文兜底取。报文若内嵌了引用正文
        # 就一并交给编排层；没有正文时不猜内容，也不把消息 ID 传进编排层。
        reply_text = ""
        raw = callback.data
        if isinstance(raw, dict):
            ref = raw.get("referenceMessage") or raw.get("referenceMsg") or {}
            if isinstance(ref, dict):
                ref_text = ref.get("text") or {}
                if isinstance(ref_text, dict):
                    reply_text = (ref_text.get("content") or "").strip()

        # respond() 内部同步调模型（requests），丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, text, {
            **self.ctx, "channel": CHANNEL, "chat_id": user_id,
            "sender": user_id, "allow_shell": True,
            "reply_text": reply_text,
            # 进度回报只能走 deliver：后台线程拿不到 session_webhook
            "notify": lambda line: send_text(user_id, line),
            "confirm_supported": True,
        })

        self.run_actions(incoming, actions)
        return AckMessage.STATUS_OK, "OK"


class CardCallbackHandler(dingtalk_stream.CallbackHandler):
    """确认卡片按钮回传：解析 pid/accept，二次授权后执行，结果回发单聊。"""

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg

    def _handle(self, msg):
        pid, accept = dingtalk_card.parse_card_action(msg)
        if not pid:
            return
        user_id = msg.user_id or ""
        ctx = {
            "cfg": self.cfg, "mock": False, "channel": CHANNEL,
            "chat_id": user_id, "sender": user_id, "allow_shell": True,
            "notify": lambda line: send_text(user_id, line),
            "confirm_supported": True,
        }
        actions = on_choice(ctx, pid, accept)
        for action in actions:
            if action.get("type") == "text" and action.get("text"):
                send_text(user_id, action["text"])

    async def process(self, callback):
        try:
            msg = dingtalk_stream.CardCallbackMessage.from_dict(callback.data)
            await asyncio.to_thread(self._handle, msg)
        except Exception as exc:
            print(f"[钉钉] 卡片回传处理异常: {exc}", flush=True)
        return AckMessage.STATUS_OK, "OK"


def main():
    load_dotenv("/etc/nopass-agent/env")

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
    client.register_callback_handler(
        dingtalk_stream.CallbackHandler.TOPIC_CARD_CALLBACK, CardCallbackHandler(cfg)
    )

    print("钉钉 Stream 客户端启动中…", flush=True)
    client.start_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
