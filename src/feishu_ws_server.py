#!/usr/bin/env python3
"""飞书智能机器人 - 长连接（WebSocket）模式入口。

与 wecom_aibot_server.py / dingtalk_stream_server.py 同构，复用同一套核心：

  聊天：    用户输入 -> LLM -> 文本回复（无 tools，无执行能力）。可改不可用。
  超级命令：/sys 开头 -> 入口硬编码匹配 -> 直接执行，不进 LLM。可用不可改。

为什么用长连接而不是回调：
- 出站 wss，无需公网入口、无需 nginx 反代、无需 Encrypt Key 解密。
- 与钉钉渠道保持一致的部署形态。

凭据（.env）：
  FEISHU_APP_ID / FEISHU_APP_SECRET   飞书自建应用凭据（长连接模式）
  AI_BASE_URL / AI_MODEL / AI_API_KEY 聊天模型配置
  AI_NAME                             机器人自称（可选）

注意：飞书长连接同一应用可多客户端并存，消息会分发。
      本进程上线前，Hermes 侧飞书渠道必须已下线。

用法：python3 feishu_ws_server.py
"""
import json
import os
import sys
import threading

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
from dotenv import load_dotenv

from config import load_config
from personal_agent import build_system_prompt, chat, match_super_command

MAX_HISTORY_TURNS = 20
CHANNEL = "飞书"

api_client = None
cfg = {}
agent_name = ""
histories = {}
hist_lock = threading.Lock()


def session_history(chat_id, sender):
    with hist_lock:
        if chat_id not in histories:
            histories[chat_id] = [{
                "role": "system",
                "content": build_system_prompt(
                    agent_name=agent_name, channel=CHANNEL, sender=sender
                ),
            }]
        return histories[chat_id]


def send_text(chat_id, text):
    """用应用身份往会话发一条文本。失败只记日志，不抛。"""
    try:
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = api_client.im.v1.message.create(req)
        if not resp.success():
            print(f"[飞书] 发送失败 code={resp.code} msg={resp.msg}", flush=True)
    except Exception as exc:
        print(f"[飞书] 发送异常: {exc}", flush=True)


def handle_message(data):
    """真正的消息处理（在独立线程里跑）。"""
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

        out = match_super_command(text, {"cfg": cfg, "mock": False, "channel": CHANNEL, "chat_id": chat_id, "sender": sender, "allow_shell": True})
        if out is None:
            history = session_history(chat_id, sender)
            history.append({"role": "user", "content": text})
            out = chat(history, cfg, False)
            history.append({"role": "assistant", "content": out})
            keep = 1 + MAX_HISTORY_TURNS * 2
            if len(history) > keep:
                del history[1:len(history) - MAX_HISTORY_TURNS * 2]

        send_text(chat_id, out)
    except Exception as exc:
        print(f"[飞书] 处理异常: {exc}", flush=True)


def on_message(data):
    """事件回调：必须立刻返回，重活丢线程，否则阻塞 ws 心跳。"""
    threading.Thread(target=handle_message, args=(data,), daemon=True).start()


def main():
    global api_client, cfg, agent_name
    load_dotenv("/etc/personal-agent/env")

    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        print("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
    agent_name = os.getenv("AI_NAME", "").strip()

    api_client = lark.Client.builder().app_id(app_id).app_secret(app_secret).build()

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
