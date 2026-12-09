#!/usr/bin/env python3
"""飞书智能机器人 - 长连接（WebSocket）模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

为什么用长连接而不是回调：
- 出站 wss，无需公网入口、无需 nginx 反代、无需 Encrypt Key 解密。
- 与钉钉渠道保持一致的部署形态。

注意：飞书长连接同一应用可多客户端并存，消息会分发。
      本进程上线前，Hermes 侧飞书渠道必须已下线。

用法：python3 feishu_ws_server.py
"""
import json
import os
import sys
import threading

import lark_oapi as lark
from dotenv import load_dotenv

from config import load_config
from deliver import deliver
from orchestrator import respond

CHANNEL = "飞书"

cfg = {}
agent_name = ""


def send_text(chat_id, text):
    """用应用身份往会话发一条文本。失败只记日志，不抛。"""
    ok, detail = deliver(CHANNEL, chat_id, text)
    if not ok:
        print(f"[飞书] 发送失败: {detail}", flush=True)


def run_actions(chat_id, actions):
    """执行编排层的动作。目前只有 text；menu 由这个渠道渲染，尚未实现。"""
    for action in actions:
        if action.get("type") == "text":
            send_text(chat_id, action["text"])
        else:
            print(f"[飞书] 暂不支持的动作：{action.get('type')}", flush=True)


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

        chat_id = getattr(message, "chat_id", "") or ""
        if not chat_id:
            return

        sender = ""
        sender_obj = getattr(event, "sender", None)
        sender_id = getattr(sender_obj, "sender_id", None)
        if sender_id is not None:
            sender = getattr(sender_id, "open_id", "") or ""

        actions = respond(text, {
            "cfg": cfg, "mock": False, "channel": CHANNEL,
            "chat_id": chat_id, "sender": sender, "allow_shell": True,
            "event_id": getattr(message, "message_id", "") or "",
            # 长命令进度：走 deliver 而不是回复通道，后台线程调用才安全
            "notify": lambda line: send_text(chat_id, line),
            # 本渠道尚未实现确认件渲染，明确自报不支持，编排层因此不会发来 confirm
            "confirm_supported": False,
        })
        run_actions(chat_id, actions)
    except Exception as exc:
        print(f"[飞书] 处理异常: {exc}", flush=True)


def on_message(data):
    """事件回调：必须立刻返回，重活丢线程，否则阻塞 ws 心跳。"""
    threading.Thread(target=handle_message, args=(data,), daemon=True).start()


def main():
    global cfg, agent_name
    load_dotenv("/etc/personal-agent/env")

    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        print("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
    agent_name = os.getenv("AI_NAME", "").strip()

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )

    ws_client = lark.ws.Client(
        app_id,
        app_secret,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )

    print("飞书长连接启动中…", flush=True)
    ws_client.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
