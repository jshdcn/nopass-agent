"""企业微信模板卡片协议：确认卡片构造与点击事件解析。

纯函数模块，不依赖 aibot SDK / cryptography，长连接与 HTTP 回调共用。
"""
import json
import uuid

ACTION_CONFIRM = "confirm"
CARD_TITLE = "命令确认"
CARD_DESC = "请确认是否执行"
SUBTITLE_MAX = 112
BUTTON_TEXT_MAX = 10


def new_task_id():
    """生成企微要求的 task_id：仅数字、字母和 _-@，单机器人内不重复。"""
    return "nopass-" + uuid.uuid4().hex


def _choice_key(pid, accept):
    payload = {"a": ACTION_CONFIRM, "pid": pid, "ok": bool(accept)}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def build_confirm_card(action, task_id=None):
    """把编排层的 confirm 动作转成企微 template_card 消息体。

    返回 {"msgtype": "template_card", "template_card": {...}}，
    长连接 reply_template_card 取 template_card，HTTP response_url 整体发送。
    """
    pid = str(action.get("id") or "").strip()
    if not pid:
        raise ValueError("confirm 动作缺少 id")
    cmd = str(action.get("text") or "").strip()
    yes = str(action.get("yes") or "接受").strip() or "接受"
    no = str(action.get("no") or "拒绝").strip() or "拒绝"
    tid = str(task_id or "").strip() or new_task_id()
    card = {
        "card_type": "button_interaction",
        "main_title": {"title": CARD_TITLE, "desc": CARD_DESC},
        "sub_title_text": _clip(cmd, SUBTITLE_MAX),
        "button_list": [
            {"text": _clip(yes, BUTTON_TEXT_MAX), "style": 1,
             "key": _choice_key(pid, True)},
            {"text": _clip(no, BUTTON_TEXT_MAX), "style": 2,
             "key": _choice_key(pid, False)},
        ],
        "task_id": tid,
    }
    return {"msgtype": "template_card", "template_card": card}


def parse_confirm_key(key):
    """解析按钮 key，返回 (pid, accept)；格式不符返回 ("", None)。"""
    if not isinstance(key, str) or not key:
        return "", None
    try:
        data = json.loads(key)
    except (ValueError, TypeError):
        return "", None
    if not isinstance(data, dict) or data.get("a") != ACTION_CONFIRM:
        return "", None
    pid = str(data.get("pid") or "").strip()
    accept = data.get("ok")
    if not pid or not isinstance(accept, bool):
        return "", None
    return pid, accept


def template_card_event_data(event):
    """兼容嵌套 template_card_event 与扁平事件字段，返回事件数据 dict。"""
    if not isinstance(event, dict):
        return {}
    nested = event.get("template_card_event")
    if isinstance(nested, dict) and nested:
        return nested
    return event


def parse_confirm_choice(event):
    """从事件结构（event 或 template_card_event）解析 (pid, accept)。"""
    data = template_card_event_data(event)
    return parse_confirm_key(data.get("event_key"))


def card_action_from_payload(payload):
    """从完整 HTTP 回调报文提取确认点击，返回 dict 或 None。"""
    if not isinstance(payload, dict):
        return None
    if str(payload.get("msgtype") or "") != "event":
        return None
    event = payload.get("event") or {}
    if not isinstance(event, dict):
        return None
    if str(event.get("eventtype") or "") != "template_card_event":
        return None
    data = template_card_event_data(event)
    pid, accept = parse_confirm_choice(data)
    if not pid:
        return None
    return {
        "pid": pid,
        "accept": accept,
        "task_id": str(data.get("task_id") or ""),
    }