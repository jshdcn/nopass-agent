#!/usr/bin/env python3
"""统一外发入口：HTTP 渠道由 deliver 发，长连接渠道交给 Connector 自己发。

调用方是 nopass-run（cron 触发的定时任务）和各渠道 adapter。入参只有
「渠道 + 会话 ID + 文本」，返回 (ok, 错误详情)。

分层约定：
  - HTTP 渠道（飞书/钉钉/微信服务号）：deliver 自己拼请求、发 HTTP；但不持有、
    不缓存、不刷新任何渠道 token。发送前通过 Connector 的本地 Unix socket
    加签接口请求加签结果，拿到临时的 headers / params / fields 后立刻发出去。
    token 只由常驻 Connector 进程单点持有，接口协议为一行 JSON：
      请求：{"action":"sign","force":false}
      响应：{"ok":true,"signed":{...}} 或 {"ok":false,"error":"..."}
  - 长连接渠道（企业微信）：连接和发送都在 Connector 进程里，deliver 通过
    /var/lib/nopass-agent/wecom.sock 递 chatid + text，由 Connector 自己发帧。
  - 微信服务号走客服消息接口 message/custom/send，受微信客服消息规则限制
    （例如用户主动发消息后 5条/48小时），超出额度或有效期会失败。

Connector 的加签结果字段：
    {
      "headers": {...},   # 可选，加签后的 HTTP 头
      "params": {...},    # 可选，附加查询参数
      "fields": {...},    # 可选，合并进 JSON body 的平台字段
    }

手工验证：
  python3 deliver.py feishu oc_xxx "测试一条"
"""
import json
import os
import socket
import sys

import requests

WECOM_SOCK = "/var/lib/nopass-agent/wecom.sock"
FEISHU_BASE = "https://open.feishu.cn/open-apis"
DINGTALK_BASE = "https://api.dingtalk.com"
WECHAT_SERVICE_BASE = "https://api.weixin.qq.com/cgi-bin"

# 渠道别名 -> 内部渠道 key
ALIASES = {
    "feishu": "feishu", "飞书": "feishu", "lark": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom", "企微": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}

# HTTP 渠道 -> 常驻 Connector 进程暴露的本地加签 socket
SIGN_SOCKETS = {
    "feishu": "/var/lib/nopass-agent/feishu-sign.sock",
    "dingtalk": "/var/lib/nopass-agent/dingtalk-sign.sock",
    "wechat-service": "/var/lib/nopass-agent/wechat-service-sign.sock",
}


def _sign_request(channel_key, force=False):
    """向常驻 Connector 进程要加签结果；deliver 不接触、不缓存 token。"""
    path = SIGN_SOCKETS.get(channel_key)
    if not path:
        raise RuntimeError(f"未知加签渠道：{channel_key}")
    if not os.path.exists(path):
        raise RuntimeError(
            f"{channel_key} 加签端点不存在（{path}），Connector 未运行或未升级"
        )
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(20)
    try:
        sock.connect(path)
        sock.sendall(
            json.dumps({"action": "sign", "force": bool(force)}).encode() + b"\n"
        )
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf.decode() or "{}")
    except Exception as exc:
        raise RuntimeError(f"{channel_key} 加签接口调用失败：{exc}")
    finally:
        sock.close()
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or f"{channel_key} 加签失败")
    signed = resp.get("signed")
    if not isinstance(signed, dict):
        raise RuntimeError(f"{channel_key} 加签接口返回格式错误")
    return signed


def _send_feishu(chat_id, text):
    signed = _sign_request("feishu")
    headers = dict(signed.get("headers") or {})
    params = {"receive_id_type": "chat_id"}
    params.update(signed.get("params") or {})
    payload = {
        "receive_id": chat_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }
    payload.update(signed.get("fields") or {})
    r = requests.post(
        f"{FEISHU_BASE}/im/v1/messages",
        params=params,
        headers=headers,
        json=payload,
        timeout=15,
    )
    data = r.json() or {}
    if data.get("code") != 0:
        return False, f"飞书 HTTP {r.status_code} {str(data)[:200]}"
    return True, ""


def _send_dingtalk(chat_id, text):
    """只发单聊：钉钉单聊推送接口按 userid 投递，这里只发一个。"""
    if (chat_id or "").startswith("cid"):
        return False, f"这是群会话 ID（{chat_id}）；本助理只支持单聊，需要 userid"
    signed = _sign_request("dingtalk")
    headers = {"Content-Type": "application/json"}
    headers.update(signed.get("headers") or {})
    params = dict(signed.get("params") or {})
    payload = {
        "userIds": [chat_id],
        "msgKey": "sampleText",
        "msgParam": json.dumps({"content": text}, ensure_ascii=False),
    }
    payload.update(signed.get("fields") or {})
    r = requests.post(
        f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
        headers=headers,
        params=params,
        json=payload,
        timeout=15,
    )
    if r.status_code == 200:
        return True, ""
    return False, f"钉钉 HTTP {r.status_code} {r.text[:200]}"


def _send_wechat_service(chat_id, text):
    """微信服务号客服消息；token 失效时重新向 Connector 要一次强制刷新的加签。"""
    for attempt in range(2):
        signed = _sign_request("wechat-service", force=(attempt == 1))
        headers = {"Content-Type": "application/json; charset=utf-8"}
        headers.update(signed.get("headers") or {})
        params = dict(signed.get("params") or {})
        payload = {
            "touser": chat_id,
            "msgtype": "text",
            "text": {"content": text},
        }
        payload.update(signed.get("fields") or {})
        r = requests.post(
            f"{WECHAT_SERVICE_BASE}/message/custom/send",
            params=params,
            headers=headers,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=8,
        )
        data = r.json() or {}
        errcode = data.get("errcode", -1)
        if errcode == 0:
            return True, ""
        if errcode in (40001, 40014, 42001) and attempt == 0:
            continue        # 令牌失效，强制刷新后重试一次
        return False, (
            f"微信服务号 HTTP {r.status_code} errcode={errcode} {str(data)[:200]}"
        )
    return False, "微信服务号推送失败"


def _send_wecom(chat_id, text):
    """企微长连接绑定：通过本地 socket 交给 Connector 进程发帧。"""
    if not os.path.exists(WECOM_SOCK):
        return False, f"企微推送端点不存在（{WECOM_SOCK}），adapter 未运行或未升级"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(20)
    try:
        sock.connect(WECOM_SOCK)
        sock.sendall(
            json.dumps({"chatid": chat_id, "text": text}, ensure_ascii=False).encode() + b"\n"
        )
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf.decode() or "{}")
        if resp.get("ok"):
            return True, ""
        return False, f"企微 adapter 返回错误：{resp.get('error', '未知')}"
    except Exception as exc:
        return False, f"企微推送端点调用失败：{exc}"
    finally:
        sock.close()


def deliver(channel, chat_id, text):
    """往指定渠道的指定会话推一条文本。返回 (ok, 错误详情)。"""
    raw = (channel or "").strip()
    key = ALIASES.get(raw) or ALIASES.get(raw.lower()) or ""
    if not key:
        return False, f"未知渠道：{channel}"
    if not chat_id:
        return False, "缺少会话 ID"
    if not text:
        return False, "内容为空"
    try:
        if key == "feishu":
            return _send_feishu(chat_id, text)
        if key == "dingtalk":
            return _send_dingtalk(chat_id, text)
        if key == "wechat-service":
            return _send_wechat_service(chat_id, text)
        if key == "wecom":
            return _send_wecom(chat_id, text)
        return False, f"未知渠道：{channel}"
    except Exception as exc:
        return False, f"{key} 推送异常：{exc}"


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("用法: deliver.py <渠道> <会话ID> <文本>")
        raise SystemExit(2)
    ok, detail = deliver(sys.argv[1], sys.argv[2], sys.argv[3])
    print("成功" if ok else f"失败：{detail}")
    raise SystemExit(1 if not ok else 0)