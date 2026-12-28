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
import json
import os
import socketserver
import sys
import threading
import time

import requests
from dotenv import load_dotenv
import dingtalk_stream
from dingtalk_stream import AckMessage

from config import load_config, profile_allows_shell, resolve_profile_config
from deliver import deliver
from dedup import make_seen
from orchestrator import respond, texts

CHANNEL = "钉钉"
CHANNEL_KEY = "dingtalk"

# 接入层自己防重投：长连接断线重连 / 上游超时重试会把同一条消息再推一遍。
# 报文标识（msgId）只在本渠道内去重用，不上交给编排层。
_seen = make_seen()

DINGTALK_API_BASE = "https://api.dingtalk.com"
_SIGN_TOKEN_LOCK = threading.Lock()
_SIGN_TOKENS = {}


def _signing_env(key, default=""):
    """读加签所需配置：进程环境优先，其次 /etc/nopass-agent/env。"""
    val = os.getenv(key, "")
    if val:
        return val
    try:
        from dotenv import dotenv_values
        return dotenv_values("/etc/nopass-agent/env").get(key) or default
    except Exception:
        return default


def _cached_signing_token(fetch, force=False):
    if not force:
        token, expires_at = _SIGN_TOKENS.get("dingtalk", ("", 0.0))
        if token and time.time() < expires_at:
            return token
    with _SIGN_TOKEN_LOCK:
        if not force:
            token, expires_at = _SIGN_TOKENS.get("dingtalk", ("", 0.0))
            if token and time.time() < expires_at:
                return token
        token, ttl = fetch()
        # 提前 2 分钟过期，避免踩边界
        _SIGN_TOKENS["dingtalk"] = (token, time.time() + max(ttl - 120, 60))
        return token


def _access_token():
    client_id = _signing_env("DINGTALK_CLIENT_ID")
    client_secret = _signing_env("DINGTALK_CLIENT_SECRET")
    if not (client_id and client_secret):
        raise RuntimeError("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET")
    resp = requests.post(
        f"{DINGTALK_API_BASE}/v1.0/oauth2/accessToken",
        json={"appKey": client_id, "appSecret": client_secret}, timeout=15,
    )
    data = resp.json() or {}
    if not data.get("accessToken"):
        raise RuntimeError(
            f"取钉钉 accessToken 失败：HTTP {resp.status_code} {str(data)[:200]}"
        )
    return data["accessToken"], int(data.get("expireIn", 7200))


def sign_request(force=False):
    """给 deliver 的 HTTP 外发提供加签头和机器人编码；token 缓存仍在本 Connector 内。"""
    token = _cached_signing_token(_access_token, force=force)
    robot_code = _signing_env("DINGTALK_ROBOT_CODE") or _signing_env("DINGTALK_CLIENT_ID")
    if not robot_code:
        raise RuntimeError("缺少 DINGTALK_ROBOT_CODE / DINGTALK_CLIENT_ID")
    return {
        "headers": {"x-acs-dingtalk-access-token": token},
        "fields": {"robotCode": robot_code},
    }


SIGN_SOCK = "/var/lib/nopass-agent/dingtalk-sign.sock"


class _SignHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            req = json.loads(self.rfile.readline().decode() or "{}")
            if req.get("action") != "sign":
                raise ValueError("unsupported action")
            signed = sign_request(force=bool(req.get("force", False)))
            resp = {"ok": True, "signed": signed}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        try:
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode() + b"\n")
            self.wfile.flush()
        except OSError:
            pass


def start_sign_server(path=None):
    """启动本地加签接口，只有本机服务账号可连；token 只留在本进程。"""
    path = path or SIGN_SOCK
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    server = socketserver.ThreadingUnixStreamServer(path, _SignHandler)
    os.chmod(path, 0o600)
    thread = threading.Thread(
        target=server.serve_forever, name="dingtalk-sign", daemon=True
    )
    thread.start()
    return server


def send_text(chat_id, text):
    """主动发一条文本。进度回报在后台线程里跑，只能走这条路。

    返回是否送达：编排层靠它统计拒收，失败不能只吞进日志。
    """
    ok, detail = deliver(CHANNEL, chat_id, text)
    if not ok:
        print(f"[钉钉] 发送失败: {detail}", flush=True)
    return ok


class BotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(self, bot_id):
        super().__init__()
        self.bot_id = bot_id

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

        # senderStaffId 只在一个企业内唯一：同一个机器人可被多个企业安装，
        # 所以映射 uid 用 <senderCorpId>:<senderStaffId> 组合，不能只用 staffId；
        # sender_id 是钉钉加密的机器人侧标识（$:LWCP_v1:$...），不是同一值域，
        # 也不拿来兜底。拿不到企业或员工身份（含平台测试/探活流量）不进任何 profile。
        corp_id = (getattr(incoming, "sender_corp_id", "") or "").strip()
        staff_id = (getattr(incoming, "sender_staff_id", "") or "").strip()
        if not (corp_id and staff_id):
            return AckMessage.STATUS_OK, "OK"
        sender = f"{corp_id}:{staff_id}"
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, self.bot_id, sender)
        if not profile:
            return AckMessage.STATUS_OK, "OK"

        conv_id = incoming.conversation_id or sender

        # 引用原文：本期钉钉不支持。真机报文只带被引用消息的 originalMsgId，
        # 不带正文；机器人开放平台也没有按消息 ID 拉正文的接口，本地消息 ID
        # 索引未实现。取不到原文时不猜内容，reply_text 留空走普通消息。
        reply_text = ""

        # respond() 内部同步调模型（requests），丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, text, {
            "cfg": pcfg, "profile": profile, "bot_id": self.bot_id,
            "mock": False, "channel": CHANNEL, "chat_id": conv_id,
            "sender": sender, "allow_shell": profile_allows_shell(pcfg),
            "reply_text": reply_text,
            # 进度回报只能走 deliver：后台线程拿不到 session_webhook
            "notify": lambda line: send_text(
                getattr(incoming, "sender_id", "") or conv_id, line),
            # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
            "confirm_supported": False,
        })

        out = texts(actions)
        if sum(1 for a in actions if a.get("type") == "text") != len(actions):
            print("[钉钉] 有未支持的动作，已跳过", flush=True)
        if out:
            # 走 session_webhook 直接回复，无需 access_token，最省事
            self.reply_text(out, incoming)
        return AckMessage.STATUS_OK, "OK"


def main():
    load_dotenv("/etc/nopass-agent/env")

    client_id = os.getenv("DINGTALK_CLIENT_ID", "").strip()
    client_secret = os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        print("缺少 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET，无法建立长连接。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)

    try:
        start_sign_server()
    except Exception as exc:
        print(f"[钉钉] 加签端点启动失败：{exc}", flush=True)
        return 1

    credential = dingtalk_stream.Credential(client_id, client_secret)
    client = dingtalk_stream.DingTalkStreamClient(credential)
    client.register_callback_handler(
        dingtalk_stream.ChatbotMessage.TOPIC, BotHandler(client_id)
    )

    print("钉钉 Stream 客户端启动中…", flush=True)
    client.start_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
