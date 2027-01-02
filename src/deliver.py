#!/usr/bin/env python3
"""主动推送统一入口：一个渠道一份实现。

调用方是 nopass-run（cron 触发的定时任务）和各渠道 adapter。入参只有
「渠道 + 会话 ID + 文本」，与触发机制无关。

只发单聊：nopass-agent 是私人助理，不进群。因此各渠道的会话 ID 一律按
「单聊对端」解释——飞书 chat_id、钉钉 userid、企微 userid。

三家能不能由任意进程直接发，取决于平台本身：
  飞书  im/v1/messages 只要应用身份 + chat_id，任何进程都能发
  钉钉  /v1.0/robot/oToMessages/batchSend 只要 access token，任何进程都能发
  企微  SDK 的 send_message 必须在已认证的 WebSocket 连接上发帧，且一个机器人
        同时只允许一条连接。所以只能由 adapter 进程代发，本模块通过
        /var/lib/nopass-agent/wecom.sock 把请求递进去。

平台应用凭据来自端点域 /etc/nopass-agent/endpoints/<channel>/apps/*.env
（没有该目录时退回 /etc/nopass-agent/env）：
  FEISHU_APP_ID / FEISHU_APP_SECRET
  DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET（robotCode 由 bot_id 传入）
  企微凭据由 adapter 进程持有，本模块不需要

手工验证：
  python3 deliver.py feishu oc_xxx "测试一条"
"""
import json
import os
import socket
import sys
import time

import requests

import endpoints
import logx

ENV_PATH = "/etc/nopass-agent/env"
WECOM_SOCK = "/var/lib/nopass-agent/wecom.sock"

FEISHU_BASE = "https://open.feishu.cn/open-apis"
DINGTALK_BASE = "https://api.dingtalk.com"

# 渠道别名 -> 内部分支
ALIASES = {
    "feishu": "feishu", "飞书": "feishu", "lark": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom", "企微": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}

# 令牌缓存：{分支: (令牌, 过期时间戳)}
_TOKENS = {}


def _env(key, default=""):
    """读配置：进程环境优先，其次 /etc/nopass-agent/env（改完即生效）。"""
    val = os.getenv(key, "")
    if val:
        return val
    try:
        from dotenv import dotenv_values
        return dotenv_values(ENV_PATH).get(key) or default
    except Exception:
        return default


def _cached(key, fetch):
    token, exp = _TOKENS.get(key, ("", 0))
    if token and time.time() < exp:
        return token
    token, ttl = fetch()
    # 提前 2 分钟过期，避免踩边界
    _TOKENS[key] = (token, time.time() + max(ttl - 120, 60))
    return token


# ---------------- 飞书 ----------------

def _resolve_app(channel, bot_id=None):
    """从端点域取平台应用凭据；bot_id 只用于匹配平台应用标识。"""
    return endpoints.find_app_credentials(channel, bot_id)


def _feishu_token(bot):
    app_id = str(bot.get("FEISHU_APP_ID") or "").strip()
    app_secret = str(bot.get("FEISHU_APP_SECRET") or "").strip()
    if not (app_id and app_secret):
        raise RuntimeError("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
    r = requests.post(
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret}, timeout=15,
    )
    data = r.json() or {}
    if not data.get("tenant_access_token"):
        raise RuntimeError(f"取 tenant_access_token 失败：HTTP {r.status_code} {str(data)[:200]}")
    return data["tenant_access_token"], int(data.get("expire", 7200))


def _send_feishu(chat_id, text, bot_id=None):
    app, err = _resolve_app("feishu", bot_id)
    if app is None:
        return False, err
    app_id = str(app.get("FEISHU_APP_ID") or "").strip()
    token = _cached(f"feishu:{app_id}", lambda: _feishu_token(app))
    r = requests.post(
        f"{FEISHU_BASE}/im/v1/messages",
        params={"receive_id_type": "chat_id"},
        headers={"Authorization": f"Bearer {token}", **logx.header()},
        json={
            "receive_id": chat_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        },
        timeout=15,
    )
    data = r.json() or {}
    if data.get("code") != 0:
        return False, f"飞书 HTTP {r.status_code} {str(data)[:200]}"
    return True, ""


# ---------------- 钉钉 ----------------

def _dingtalk_token(app):
    client_id = str(app.get("DINGTALK_CLIENT_ID") or "").strip()
    client_secret = str(app.get("DINGTALK_CLIENT_SECRET") or "").strip()
    if not (client_id and client_secret):
        raise RuntimeError("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET")
    r = requests.post(
        f"{DINGTALK_BASE}/v1.0/oauth2/accessToken",
        json={"appKey": client_id, "appSecret": client_secret}, timeout=15,
    )
    data = r.json() or {}
    if not data.get("accessToken"):
        raise RuntimeError(f"取钉钉 accessToken 失败：HTTP {r.status_code} {str(data)[:200]}")
    return data["accessToken"], int(data.get("expireIn", 7200))


def _send_dingtalk(chat_id, text, bot_id=None):
    """只发单聊：nopass-agent 是私人助理，不进群。

    钉钉单聊推送接口按 userid 投递，接口本身最多支持 20 个 userid 批量，
    这里只发一个。
    """
    if (chat_id or "").startswith("cid"):
        return False, f"这是群会话 ID（{chat_id}）；本助理只支持单聊，需要 userid"
    app, err = _resolve_app("dingtalk", bot_id)
    if app is None:
        return False, err
    client_id = str(app.get("DINGTALK_CLIENT_ID") or "").strip()
    token = _cached(f"dingtalk:{client_id}", lambda: _dingtalk_token(app))
    robot_code = str(bot_id or "").strip()
    if not robot_code:
        return False, "缺少 bot_id（钉钉 robotCode）"
    r = requests.post(
        f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
        headers={
            "x-acs-dingtalk-access-token": token,
            "Content-Type": "application/json",
            **logx.header(),
        },
        json={
            "robotCode": robot_code,
            "userIds": [chat_id],
            "msgKey": "sampleText",
            "msgParam": json.dumps({"content": text}, ensure_ascii=False),
        },
        timeout=15,
    )
    if r.status_code == 200:
        return True, ""
    return False, f"钉钉 HTTP {r.status_code} {r.text[:200]}"


# ---------------- 企业微信 ----------------

def _send_wecom(chat_id, text, bot_id=None):
    """递交给 adapter 进程，由它在自己的长连接上发帧。"""
    if not os.path.exists(WECOM_SOCK):
        return False, f"企微推送端点不存在（{WECOM_SOCK}），adapter 未运行或未升级"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(20)
    try:
        sock.connect(WECOM_SOCK)
        payload = {"chatid": chat_id, "text": text}
        if bot_id:
            payload["bot_id"] = bot_id
        trace_id = logx.current_trace_id()
        if trace_id:
            payload["trace_id"] = trace_id
        sock.sendall(
            json.dumps(payload, ensure_ascii=False).encode() + b"\n"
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


# ---------------- 入口 ----------------

def deliver(channel, chat_id, text, bot_id=None):
    """往指定渠道的指定会话推一条文本。返回 (ok, 错误详情)。

    bot_id 用于多机器人渠道选择出站凭据；只有单 bot 的旧部署可以省略。
    """
    raw = (channel or "").strip()
    key = ALIASES.get(raw) or ALIASES.get(raw.lower()) or ""
    if not key:
        return False, f"未知渠道：{channel}"
    if not chat_id:
        return False, "缺少会话 ID"
    if not text:
        return False, "内容为空"
    transport = {
        "feishu": "http",
        "dingtalk": "http",
        "wecom": "wecom_socket",
        "wechat-service": "wechat_service",
    }.get(key, "")
    started = time.time()
    ok = False
    detail = ""
    et = ""
    try:
        if key == "feishu":
            ok, detail = _send_feishu(chat_id, text, bot_id)
        elif key == "dingtalk":
            ok, detail = _send_dingtalk(chat_id, text, bot_id)
        elif key == "wechat-service":
            ok, detail = False, "微信服务号暂不支持主动推送（仅回调回复）"
        else:
            ok, detail = _send_wecom(chat_id, text, bot_id)
    except Exception as exc:
        et = logx.error_type(exc)
        ok, detail = False, f"{key} 推送异常：{exc}"
    finally:
        logx.log_event(
            "outbound_result",
            channel=key,
            chat_id_fp=logx.fp(chat_id) if chat_id else "",
            bot_id_fp=logx.fp(bot_id) if bot_id else "",
            transport=transport,
            ok=bool(ok),
            fallback=False,
            elapsed_ms=int((time.time() - started) * 1000),
            error_type=et,
            error=logx.safe_text(detail) if detail else "",
        )
    return ok, detail


if __name__ == "__main__":
    logx.setup()
    if not logx.current_trace_id():
        logx.bind_trace(logx.new_trace_id())
    if len(sys.argv) < 4:
        logx.log_event("cli_deliver", result="usage_error", level="error",
                       message="用法: deliver.py <渠道> <会话ID> <文本>")
        raise SystemExit(2)
    bot_id = sys.argv[4] if len(sys.argv) > 4 else None
    ok, detail = deliver(sys.argv[1], sys.argv[2], sys.argv[3], bot_id)
    logx.log_event("cli_deliver", result=("ok" if ok else "failed"), channel=sys.argv[1], level="info" if ok else "error",
                   message=("成功" if ok else f"失败：{detail}"))
    raise SystemExit(0 if ok else 1)
