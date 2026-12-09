"""飞书确认卡片渲染与回传解析（纯函数，不依赖 SDK，便于离线测试）。

编排层产出中立的 confirm 动作：
    {"type": "confirm", "id": pid, "text": cmd, "yes": "接受", "no": "拒绝"}
本模块负责两件与飞书报文强相关、又不该塞进 adapter 主流程的事：
  build_confirm_card  把 confirm 动作渲染成飞书交互卡片 JSON
  parse_card_action   把 card.action.trigger 回传解析成 (pid, accept)

命令正文只留在编排层的 _PENDING 里，卡片按钮的 value 只带 pid —— 用户点按钮
不会把命令正文回传，避免渠道回传内容被当成可执行命令。
"""
import json


def build_confirm_card(action):
    """confirm 动作 -> 飞书交互卡片 JSON 字符串（card 1.0 结构）。

    按钮 value 只带取件 pid 与 accept 标记；yes/no 文案来自动作本身。
    用 card 1.0 的 action/button 结构，long-connection 下 card.action.trigger
    回调可直接拿到 action.value。
    """
    pid = str(action.get("id") or "")
    text = str(action.get("text") or "")
    yes = str(action.get("yes") or "接受")
    no = str(action.get("no") or "拒绝")
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "命令确认"},
            "template": "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**待执行命令：**\n{text}"},
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": yes},
                        "type": "primary",
                        "value": {"pid": pid, "accept": "yes"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": no},
                        "type": "default",
                        "value": {"pid": pid, "accept": "no"},
                    },
                ],
            },
        ],
    }
    return json.dumps(card, ensure_ascii=False)


def parse_card_action(data):
    """card.action.trigger 回传 -> (pid, accept)；解析不出返回 (None, False)。

    兼容两种取法：
    - 标准结构 data.event.action.value = {"pid": ..., "accept": ...}
    - value 是 JSON 字符串时先 loads
    只认本模块写出去的键名，任何来源不明的回传都不给出 pid。
    """
    event = getattr(data, "event", None)
    action = getattr(event, "action", None)
    value = getattr(action, "value", None)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return None, False
    if not isinstance(value, dict):
        return None, False
    pid = value.get("pid")
    if not isinstance(pid, str) or not pid:
        return None, False
    accept = str(value.get("accept") or "").lower() == "yes"
    return pid, accept
