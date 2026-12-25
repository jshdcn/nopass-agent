"""钉钉确认卡片渲染与回传解析（纯函数，不依赖 SDK，便于离线测试）。

编排层产出中立的 confirm 动作：
    {"type": "confirm", "id": pid, "text": cmd, "yes": ..., "no": ...}

钉钉互动卡片走 StandardCard，按钮事件类型为 request（回传请求）。回传统一落在
回调报文的 cardPrivateData 里：
  - params：卡片模板在搭建平台配好的回传参数，可直接带 pid/accept；
  - actionIds：被点按钮的组件 id。代码直出的卡片把 pid/accept 编进按钮 id 兜底。

解析只认本模块写出去的键名与 id 前缀；来源不明的回传一律不给 pid。
命令正文不进按钮回传值，避免渠道回传内容被当成可执行命令。
"""
import json

_PREFIX_YES = "yes_"
_PREFIX_NO = "no_"


def build_confirm_card(action):
    """confirm 动作 -> 钉钉 StandardCard 卡片 dict（adapter 再 json.dumps 进 cardData）。

    按钮 id 编码 yes_<pid> / no_<pid>，回传时从 actionIds 还原；params 通道
    若能带值，解析时优先取 params。
    """
    pid = str(action.get("id") or "")
    text = str(action.get("text") or "")
    yes = str(action.get("yes") or "接受")
    no = str(action.get("no") or "拒绝")
    yes_id = f"{_PREFIX_YES}{pid}"
    no_id = f"{_PREFIX_NO}{pid}"
    return {
        "config": {"autoLayout": True, "enableForward": True},
        "header": {"title": {"type": "text", "text": "命令确认"}},
        "contents": [
            {
                "type": "markdown",
                "id": f"md_{pid}",
                "text": f"**待执行命令：**\n{text}",
            },
            {
                "type": "action",
                "id": f"act_{pid}",
                "actions": [
                    {
                        "type": "button",
                        "label": {"type": "text", "text": yes, "id": yes_id},
                        "actionType": "request",
                        "status": "primary",
                        "id": yes_id,
                    },
                    {
                        "type": "button",
                        "label": {"type": "text", "text": no, "id": no_id},
                        "actionType": "request",
                        "status": "normal",
                        "id": no_id,
                    },
                ],
            },
        ],
    }


def _parse_params(params):
    if not isinstance(params, dict):
        return None, False
    pid = params.get("pid")
    if not isinstance(pid, str) or not pid:
        return None, False
    accept = str(params.get("accept") or "").lower() == "yes"
    return pid, accept


def _parse_action_id(button_id):
    if not isinstance(button_id, str):
        return None, False
    if button_id.startswith(_PREFIX_YES):
        return button_id[len(_PREFIX_YES):], True
    if button_id.startswith(_PREFIX_NO):
        return button_id[len(_PREFIX_NO):], False
    return None, False


def parse_card_action(message):
    """卡片回调 -> (pid, accept)；解析不出返回 (None, False)。

    message 需带 ``content``（dict 或 JSON 字符串），结构同 SDK 的
    CardCallbackMessage.content：``{"cardPrivateData": {"params": {...},
    "actionIds": [...]}}``。
    """
    content = getattr(message, "content", None)
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except Exception:
            return None, False
    if not isinstance(content, dict):
        return None, False

    private = content.get("cardPrivateData")
    if not isinstance(private, dict):
        return None, False

    pid, accept = _parse_params(private.get("params"))
    if pid:
        return pid, accept

    action_ids = private.get("actionIds") or []
    if isinstance(action_ids, list) and action_ids:
        pid, accept = _parse_action_id(action_ids[0])
    return (pid, accept) if pid else (None, False)
