#!/usr/bin/env python3
"""微信服务号 - 回调（webhook）模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

与其余三个渠道的差别：
- 长连接改回调：微信服务器 POST 到本机 /wechat，5 秒内收不到响应就断连重试，
  所以验签解密、入队后立刻回 200 success，重活由后台队列处理，
  回复统一走客服消息接口（用户 48 小时内有交互才可发）。
- 关注/取关事件：subscribe 时若该渠道开了自动建 profile
  （PROFILE_AUTO_CREATE=wechat-service）就按模板建一个专属 profile；
  unsubscribe 时按微信隐私要求删除该用户信息（映射行、自动建的 profile、
  会话历史、待确认命令）。

连接域（/etc/nopass-agent/endpoints/wechat-service/endpoint.env，或旧 env）：
  WECHAT_SERVICE_TOKEN / WECHAT_SERVICE_ENCODING_AES_KEY
  WECHAT_SERVICE_LISTEN_HOST（默认 127.0.0.1）/ WECHAT_SERVICE_LISTEN_PORT（默认 9002）
平台应用凭据（/etc/nopass-agent/endpoints/wechat-service/apps/*.env，或旧 env）：
  WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET

用法：python3 wechat_service_server.py
"""
import json
import logging
import os
import queue
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests
from dotenv import load_dotenv

import endpoints
from bot_identity import channel_key
from config import (
    delete_profile,
    ensure_profile,
    load_profile_config,
)
from dedup import make_seen
from orchestrator import purge_session, respond
from profile_memory import clear_profile_memory
from wxcrypto import WXBizMsgCrypt

CHANNEL = "微信服务号"
CHANNEL_KEY = "wechat-service"
CALLBACK_PATH = "/wechat"
API_BASE = "https://api.weixin.qq.com/cgi-bin"

log = logging.getLogger("nopass.wechat-service")

# 接入层自己防重投：报文 MsgId / 事件 CreateTime 只在本渠道去重用。
_seen = make_seen(lock=threading.Lock())
TASK_QUEUE = queue.Queue()

BOT_ID = ""
CRYPT = None

# 业务层凭据缓存：app_id -> 配置；入站解密只用实例 env 的端点密钥。
_APPS = {}

_token_lock = threading.Lock()
_tokens = {}        # app_id -> {"value": token, "expires_at": ts}


def _default_bot_id():
    if BOT_ID:
        return BOT_ID
    if _APPS:
        return next(iter(_APPS))
    return endpoints.endpoint_value(channel_key(CHANNEL_KEY),
                                    "WECHAT_SERVICE_APP_ID")


def _bot_cfg(bot_id=None):
    """按平台 app_id 从连接域取对应应用凭据。"""
    bid = str(bot_id or "").strip() or _default_bot_id()
    if bid and bid in _APPS:
        return bid, _APPS[bid]
    if bid:
        cfg, _err = endpoints.find_app_credentials(CHANNEL_KEY, bid)
        if cfg:
            return bid, cfg
    if not bid and len(_APPS) == 1:
        only = next(iter(_APPS))
        return only, _APPS[only]
    return bid, {}


def access_token(force=False, bot_id=None):
    """access_token 缓存；过期前 2 分钟刷新。失败返回空串。"""
    bid, cfg = _bot_cfg(bot_id)
    app_id = str(cfg.get("WECHAT_SERVICE_APP_ID") or bid or "").strip()
    app_secret = str(cfg.get("WECHAT_SERVICE_APP_SECRET") or "").strip()
    if not (app_id and app_secret):
        log.error("缺少 WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET")
        return ""
    with _token_lock:
        cached = _tokens.get(app_id, {"value": "", "expires_at": 0.0})
        if not force and cached["value"] and time.time() < cached["expires_at"]:
            return cached["value"]
        try:
            resp = requests.get(
                f"{API_BASE}/token",
                params={
                    "grant_type": "client_credential",
                    "appid": app_id,
                    "secret": app_secret,
                },
                timeout=8,
            )
            data = resp.json()
        except Exception as exc:
            log.error("获取 access_token 异常(%s): %s", app_id, exc)
            return ""
        token = data.get("access_token") or ""
        if not token:
            log.error("获取 access_token 失败(%s): errcode=%s",
                      app_id, data.get("errcode"))
            return ""
        _tokens[app_id] = {
            "value": token,
            "expires_at": time.time() + max(int(data.get("expires_in", 7200)) - 120, 60),
        }
        return token


def send_text(openid, content, bot_id=None):
    """客服消息推送文本。返回是否送达。"""
    for attempt in range(2):
        token = access_token(force=(attempt == 1), bot_id=bot_id)
        if not token:
            return False
        payload = {"touser": openid, "msgtype": "text", "text": {"content": content}}
        try:
            resp = requests.post(
                f"{API_BASE}/message/custom/send",
                params={"access_token": token},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=8,
            )
            data = resp.json()
        except Exception as exc:
            log.error("客服消息推送异常: %s", exc)
            return False
        errcode = data.get("errcode", -1)
        if errcode == 0:
            return True
        if errcode in (40001, 40014, 42001) and attempt == 0:
            continue        # 令牌失效，强制刷新后重试一次
        log.warning("客服消息推送失败 errcode=%s", errcode)
        return False
    return False


def _ctx_for(profile, pcfg, openid, bot_id=None):
    bid = bot_id or _default_bot_id()
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bid,
        "mock": False, "channel": CHANNEL, "chat_id": openid, "sender": openid,
        # 服务号渠道整体不给 shell：不看 profile 配置，手工映射到既有 profile 也一样
        "allow_shell": False,
        "notify": lambda line, b=bid: send_text(openid, line, b),
        # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
        "confirm_supported": False,
    }


def _process_message(openid, text, bot_id=None):
    bid = bot_id or _default_bot_id()
    profile = ensure_profile(CHANNEL_KEY, bid, openid)
    if not profile:
        # 未映射且渠道未开自动建：不进任何 profile，与其它渠道一致不回复
        log.info("未命中 profile 且未开自动创建，消息忽略")
        return
    pcfg = load_profile_config(profile)
    actions = respond(text, _ctx_for(profile, pcfg, openid, bid))
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            if action.get("text"):
                send_text(openid, action["text"], bid)
        else:
            log.info("暂不支持的动作 type=%s profile=%s", kind, profile)


def _process_task(task):
    kind = task.get("kind")
    openid = task.get("openid", "")
    bot_id = task.get("bot_id") or _default_bot_id()
    if kind == "subscribe":
        profile = ensure_profile(CHANNEL_KEY, bot_id, openid)
        log.info("关注事件 bot_id=%s profile=%s", bot_id, profile or "（未创建）")
    elif kind == "unsubscribe":
        removed = delete_profile(CHANNEL_KEY, bot_id, openid)
        for profile in removed:
            if not purge_session(profile, CHANNEL, openid,
                                 bot_id=bot_id, user_id=openid):
                log.warning("取关清理：历史存储未删除 profile=%s", profile)
            if profile.startswith("auto-") and not clear_profile_memory(profile):
                log.warning("取关清理：长期记忆未删除 profile=%s", profile)
        log.info("取关事件 bot_id=%s 已清理 profile 数=%s", bot_id, len(removed))
    else:
        _process_message(openid, task.get("text", ""), bot_id)


def _worker_loop():
    while True:
        task = TASK_QUEUE.get()
        try:
            _process_task(task)
        except Exception as exc:
            log.exception("处理任务异常 kind=%s: %s", task.get("kind"), exc)
        finally:
            TASK_QUEUE.task_done()


def _text_of(root, tag):
    node = root.find(tag)
    return node.text if node is not None and node.text else ""


def _message_text(root, msg_type):
    """把微信消息归一化成喂给模型的文本；不支持的类型返回空串。"""
    if msg_type == "text":
        return _text_of(root, "Content").strip()
    if msg_type == "link":
        title = _text_of(root, "Title")
        description = _text_of(root, "Description")
        url = _text_of(root, "Url")
        return ("用户分享了一个链接，请先读取链接内容再回答；若用户没有附带问题，"
                f"请简述要点。\n标题：{title}\n摘要：{description}\n链接：{url}")
    if msg_type == "voice":
        return _text_of(root, "Recognition") or (
            "用户发送了一条语音，但微信没有提供语音识别文本；"
            "请提示用户改用文字描述问题。")
    return ""


def _dispatch(root, bot_id=None):
    bid = bot_id or _default_bot_id()
    msg_type = _text_of(root, "MsgType")
    openid = _text_of(root, "FromUserName")
    msg_id = _text_of(root, "MsgId")
    event = _text_of(root, "Event")
    create_time = _text_of(root, "CreateTime")
    if not openid:
        return
    if msg_type == "event" and event in ("subscribe", "unsubscribe"):
        # 事件没有 MsgId，按微信推荐的 FromUserName + CreateTime 排重
        if not _seen.first_seen(f"{bid}:evt:{openid}:{create_time}:{event}"):
            return
        TASK_QUEUE.put({"kind": event, "openid": openid, "bot_id": bid})
        log.info("事件已入队 event=%s queue=%s", event, TASK_QUEUE.qsize())
        return
    if msg_type == "event":
        return          # 其他事件（菜单点击等）暂不处理
    text = _message_text(root, msg_type)
    if not text:
        return
    msg_key = f"msgid:{msg_id}" if msg_id else f"evt:{openid}:{create_time}:{msg_type}"
    if not _seen.first_seen(f"{bid}:{msg_key}"):
        return
    TASK_QUEUE.put({"kind": "message", "openid": openid, "text": text,
                    "bot_id": bid})
    log.info("消息已入队 type=%s len=%s queue=%s", msg_type, len(text), TASK_QUEUE.qsize())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body=""):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        """服务器配置验签。"""
        if urlparse(self.path).path != CALLBACK_PATH:
            self._send(404)
            return
        qs = parse_qs(urlparse(self.path).query)
        signature = qs.get("signature", [""])[0]
        timestamp = qs.get("timestamp", [""])[0]
        nonce = qs.get("nonce", [""])[0]
        echostr = qs.get("echostr", [""])[0]
        crypt = CRYPT
        if crypt is None:
            self._send(500, "missing endpoint key")
            return
        got = crypt.verify_url(signature, timestamp, nonce, echostr)
        if got is not None:
            self._send(200, got)
            return
        self._send(403, "forbidden")

    def do_POST(self):
        if urlparse(self.path).path != CALLBACK_PATH:
            self._send(404)
            return
        try:
            code, body = self._handle_post()
        except Exception as exc:
            log.exception("POST 处理异常: %s", exc)
            code, body = 200, "success"
        try:
            self._send(code, body)
        except OSError:
            pass

    def _handle_post(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > 1024 * 1024:
            return 400, ""
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        qs = parse_qs(urlparse(self.path).query)
        msg_signature = qs.get("msg_signature", [""])[0]
        timestamp = qs.get("timestamp", [""])[0]
        nonce = qs.get("nonce", [""])[0]
        outer = ET.fromstring(raw)
        msg_encrypt = _text_of(outer, "Encrypt")
        if not msg_encrypt:
            log.warning("POST 缺少 Encrypt")
            return 403, "forbidden"
        crypt = CRYPT
        if crypt is None:
            log.warning("POST 缺少端点密钥")
            return 500, "missing endpoint key"
        if not crypt.verify_signature(
                msg_signature, timestamp, nonce, msg_encrypt):
            log.warning("POST 签名校验失败")
            return 403, "forbidden"
        try:
            xml_text, app_id = crypt.decrypt_with_appid(msg_encrypt)
            root = ET.fromstring(xml_text)
        except Exception:
            log.warning("POST 解密失败")
            return 403, "forbidden"
        _dispatch(root, app_id)
        return 200, "success"


def _load_endpoint_apps():
    """加载连接域中的应用凭据（app_id/app_secret），不保存 bot 绑定。"""
    apps = endpoints.load_app_credentials(channel_key(CHANNEL_KEY))
    by_id = {}
    for cfg_item in apps:
        app_id = str(cfg_item.get("WECHAT_SERVICE_APP_ID") or "").strip()
        app_secret = str(cfg_item.get("WECHAT_SERVICE_APP_SECRET") or "").strip()
        name = cfg_item.get("_name") or app_id or "default"
        if not (app_id and app_secret):
            raise RuntimeError(
                f"微信服务号应用 {name} 缺少 "
                "WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET")
        if app_id in by_id:
            raise RuntimeError(f"微信服务号 app_id 重复：{app_id}")
        by_id[app_id] = cfg_item
        log.info("微信服务号应用凭据 %s: app_id=%s", name, app_id)
    if not by_id:
        raise RuntimeError("没有可用的微信服务号应用凭据")
    return by_id


def _load_endpoint_crypt():
    env = endpoints.endpoint_env(channel_key(CHANNEL_KEY))
    token = str(env.get("WECHAT_SERVICE_TOKEN") or "").strip()
    aes_key = str(env.get("WECHAT_SERVICE_ENCODING_AES_KEY") or "").strip()
    if not (token and aes_key):
        raise RuntimeError(
            "缺少 WECHAT_SERVICE_TOKEN / "
            "WECHAT_SERVICE_ENCODING_AES_KEY")
    return WXBizMsgCrypt(token, aes_key, "")


def main():
    global BOT_ID, CRYPT, _APPS
    load_dotenv("/etc/nopass-agent/env")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
    )
    try:
        apps = _load_endpoint_apps()
        crypt = _load_endpoint_crypt()
    except Exception as exc:
        print(f"{exc}，无法接收回调。", flush=True)
        return 1
    _APPS = apps
    BOT_ID = next(iter(bots))
    CRYPT = crypt

    for i in range(2):
        threading.Thread(target=_worker_loop, name=f"wechat-service-worker-{i}", daemon=True).start()

    endpoint_cfg = endpoints.endpoint_env(channel_key(CHANNEL_KEY))
    host = str(endpoint_cfg.get("WECHAT_SERVICE_LISTEN_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(endpoint_cfg.get("WECHAT_SERVICE_LISTEN_PORT") or "9002")
    server = ThreadingHTTPServer((host, port), Handler)
    log.info("微信服务号回调启动 %s:%s path=%s",
             host, port, CALLBACK_PATH)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
