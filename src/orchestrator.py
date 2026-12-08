#!/usr/bin/env python3
"""编排层：决定说什么。

只产出渠道中立的动作，不认识任何渠道的报文结构。
接入层负责把动作变成按钮/文字/卡片，并执行发送。

动作：
  {"type": "text", "text": "..."}
  {"type": "menu", "options": [{"id": "...", "label": "..."}]}

菜单只带 id 与文案；按钮长什么样、点了之后回传什么，都是接入层的事。
接入层把点击归一化成 {"type": "choice", "id": "..."} 再送回来。
"""
from personal_agent import build_system_prompt, chat, match_command


def text(content):
    return {"type": "text", "text": content}


def menu(options):
    """options: [{"id": ..., "label": ...}]"""
    return {"type": "menu", "options": list(options)}


def respond(content, ctx, history=None):
    """被动回复：命令优先，其次聊天。返回动作列表。

    history 由接入层持有（会话存储是它的事），这里只往里追加。
    命令命中时不动 history——那不是对话。
    """
    command_out = match_command(content, ctx)
    if command_out is not None:
        return [text(command_out)]

    messages = history if history is not None else []
    if not messages:
        messages.append({
            "role": "system",
            "content": build_system_prompt(channel=ctx.get("channel")),
        })
    messages.append({"role": "user", "content": content})
    out = chat(messages, ctx["cfg"], ctx.get("mock", False))
    messages.append({"role": "assistant", "content": out})
    return [text(out)]


def push(prompt, cfg, agent_name=""):
    """主动推送：单轮，不读写会话历史。"""
    messages = [
        {
            "role": "system",
            "content": build_system_prompt(agent_name=agent_name, channel="定时任务"),
        },
        {"role": "user", "content": prompt},
    ]
    return [text(chat(messages, cfg, False))]


def texts(actions):
    """接入层的便利函数：把一批 text 动作合成一条消息。"""
    return "\n".join(a["text"] for a in actions if a.get("type") == "text")
