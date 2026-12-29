#!/usr/bin/env python3
"""宿主出站路由：把渠道 + 会话 + 内容交给对应连接器插件的 send。

具体 token、加签、HTTP 请求与平台协议全部在连接器插件内；本模块只做
渠道别名解析和结果归一化，不保存任何渠道凭据或令牌。
"""
import sys

from connector_runtime import get_connector_manager

ALIASES = {
    "feishu": "feishu", "飞书": "feishu", "lark": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom", "企微": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}


def channel_key(channel):
    raw = (channel or "").strip()
    return ALIASES.get(raw) or ALIASES.get(raw.lower()) or ""


def _send(channel, chat_id, payload):
    key = channel_key(channel)
    if not key:
        return False, f"未知渠道：{channel}"
    if not chat_id:
        return False, "缺少会话 ID"
    try:
        result = get_connector_manager().send(key, payload)
    except Exception as exc:
        return False, f"{key} 推送异常：{exc}"
    if result.get("ok"):
        return True, ""
    return False, result.get("detail") or f"{key} 发送失败"


def deliver(channel, chat_id, text):
    """往指定渠道的指定会话推一条文本。返回 (ok, 错误详情)。"""
    if not text:
        return False, "内容为空"
    return _send(channel, chat_id, {
        "kind": "text",
        "chat_id": str(chat_id),
        "text": str(text),
    })


def deliver_action(channel, chat_id, action, sender=""):
    """发送编排层动作（text / confirm 等）；由连接器插件负责渲染。"""
    if not isinstance(action, dict):
        return False, "动作必须是对象"
    return _send(channel, chat_id, {
        "kind": "action",
        "chat_id": str(chat_id),
        "sender": str(sender or ""),
        "action": action,
    })


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("用法: deliver.py <渠道> <会话ID> <文本>")
        raise SystemExit(2)
    ok, detail = deliver(sys.argv[1], sys.argv[2], sys.argv[3])
    print("成功" if ok else f"失败：{detail}")
    raise SystemExit(0 if ok else 1)