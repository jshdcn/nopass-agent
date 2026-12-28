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

凭据（/etc/nopass-agent/env）：
  WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET / WECHAT_SERVICE_TOKEN / WECHAT_SERVICE_ENCODING_AES_KEY
  WECHAT_SERVICE_LISTEN_HOST（默认 127.0.0.1）/ WECHAT_SERVICE_LISTEN_PORT（默认 9002）

用法：python3 wechat_service_server.py
"""
import json
import logging
import os
import queue
import socketserver
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests
from dotenv import load_dotenv

from config import (
    delete_profile,
    ensure_profile,
    load_profile_config,
)
from dedup import make_seen
from deliver import deliver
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

_token_lock = threading.Lock()
_token = {"value": "", "expires_at": 0.0}


def access_token(force=False):
    """access_token 缓存；过期前 2 分钟刷新。失败返回空串。"""
    with _token_lock:
        if not force and _token["value"] and time.time() < _token["expires_at"]:
            return _token["value"]
        try:
            resp = requests.get(
                f"{API_BASE}/token",
                params={
                    "grant_type": "client_credential",
                    "appid": os.getenv("WECHAT_SERVICE_APP_ID", ""),
                    "secret": os.getenv("WECHAT_SERVICE_APP_SECRET", ""),
                },
                timeout=8,
            )
            data = resp.json()
        except Exception as exc:
            log.error("获取 access_token 异常: %s", exc)
            return ""
        token = data.get("access_token") or ""
        if not token:
            log.error("获取 access_token 失败: errcode=%s", data.get("errcode"))
            return ""
        _token["value"] = token
        _token["expires_at"] = time.time() + max(int(data.get("expires_in", 7200)) - 120, 60)
        return token


def sign_request(force=False):
    """给 deliver 的 HTTP 外发提供加签参数；token 缓存和刷新都在本进程内。"""
    token = access_token(force=force)
    if not token:
        raise RuntimeError("获取微信服务号 access_token 失败")
    return {"params": {"access_token": token}}


SIGN_SOCK = "/var/lib/nopass-agent/wechat-service-sign.sock"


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
        target=server.serve_forever, name="wechat-service-sign", daemon=True
    )
    thread.start()
    return server


def send_text(openid, content):
    """客服消息推送文本（HTTP 请求统一由 deliver 发）。返回是否送达。"""
    ok, detail = deliver(CHANNEL, openid, content)
    if not ok:
        log.warning("客服消息推送失败: %s", detail)
    return ok


def _ctx_for(profile, pcfg, openid):
    return {
        "cfg": pcfg, "profile": profile, "bot_id": BOT_ID,
        "mock": False, "channel": CHANNEL, "chat_id": openid, "sender": openid,
        # 服务号渠道整体不给 shell：不看 profile 配置，手工映射到既有 profile 也一样
        "allow_shell": False,
        "notify": lambda line: send_text(openid, line),
        # 本渠道未实现确认卡片渲染，编排层因此不会发来 confirm
        "confirm_supported": False,
    }


def _process_message(openid, text):
    profile = ensure_profile(CHANNEL_KEY, BOT_ID, openid)
    if not profile:
        # 未映射且渠道未开自动建：不进任何 profile，与其它渠道一致不回复
        log.info("未命中 profile 且未开自动创建，消息忽略")
        return
    pcfg = load_profile_config(profile)
    actions = respond(text, _ctx_for(profile, pcfg, openid))
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            if action.get("text"):
                send_text(openid, action["text"])
        else:
            log.info("暂不支持的动作 type=%s profile=%s", kind, profile)


def _process_task(task):
    kind = task.get("kind")
    openid = task.get("openid", "")
    if kind == "subscribe":
        profile = ensure_profile(CHANNEL_KEY, BOT_ID, openid)
        log.info("关注事件 profile=%s", profile or "（未创建）")
    elif kind == "unsubscribe":
        removed = delete_profile(CHANNEL_KEY, BOT_ID, openid)
        for profile in removed:
            if not purge_session(profile, CHANNEL, openid):
                log.warning("取关清理：历史存储未删除 profile=%s", profile)
            if profile.startswith("auto-") and not clear_profile_memory(profile):
                log.warning("取关清理：长期记忆未删除 profile=%s", profile)
        log.info("取关事件已清理 profile 数=%s", len(removed))
    else:
        _process_message(openid, task.get("text", ""))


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


def _dispatch(root):
    msg_type = _text_of(root, "MsgType")
    openid = _text_of(root, "FromUserName")
    msg_id = _text_of(root, "MsgId")
    event = _text_of(root, "Event")
    create_time = _text_of(root, "CreateTime")
    if not openid:
        return
    if msg_type == "event" and event in ("subscribe", "unsubscribe"):
        # 事件没有 MsgId，按微信推荐的 FromUserName + CreateTime 排重
        if not _seen.first_seen(f"evt:{openid}:{create_time}:{event}"):
            return
        TASK_QUEUE.put({"kind": event, "openid": openid})
        log.info("事件已入队 event=%s queue=%s", event, TASK_QUEUE.qsize())
        return
    if msg_type == "event":
        return          # 其他事件（菜单点击等）暂不处理
    text = _message_text(root, msg_type)
    if not text:
        return
    msg_key = f"msgid:{msg_id}" if msg_id else f"evt:{openid}:{create_time}:{msg_type}"
    if not _seen.first_seen(msg_key):
        return
    TASK_QUEUE.put({"kind": "message", "openid": openid, "text": text})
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
        echostr = CRYPT.verify_url(
            qs.get("signature", [""])[0], qs.get("timestamp", [""])[0],
            qs.get("nonce", [""])[0], qs.get("echostr", [""])[0])
        if echostr is None:
            self._send(403, "forbidden")
            return
        log.info("服务器配置验签成功")
        self._send(200, echostr)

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
        if not msg_encrypt or not CRYPT.verify_signature(
                msg_signature, timestamp, nonce, msg_encrypt):
            log.warning("POST 签名校验失败")
            return 403, "forbidden"
        root = ET.fromstring(CRYPT.decrypt(msg_encrypt))
        _dispatch(root)
        return 200, "success"


def main():
    global BOT_ID, CRYPT
    load_dotenv("/etc/nopass-agent/env")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
    )
    app_id = os.getenv("WECHAT_SERVICE_APP_ID", "").strip()
    app_secret = os.getenv("WECHAT_SERVICE_APP_SECRET", "").strip()
    token = os.getenv("WECHAT_SERVICE_TOKEN", "").strip()
    aes_key = os.getenv("WECHAT_SERVICE_ENCODING_AES_KEY", "").strip()
    if not (app_id and app_secret and token and aes_key):
        print("缺少 WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET / "
              "WECHAT_SERVICE_TOKEN / WECHAT_SERVICE_ENCODING_AES_KEY，无法接收回调。")
        return 1
    BOT_ID = app_id
    CRYPT = WXBizMsgCrypt(token, aes_key, app_id)
    try:
        start_sign_server()
    except Exception as exc:
        log.error("加签端点启动失败: %s", exc)
        return 1

    for i in range(2):
        threading.Thread(target=_worker_loop, name=f"wechat-service-worker-{i}", daemon=True).start()

    host = os.getenv("WECHAT_SERVICE_LISTEN_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("WECHAT_SERVICE_LISTEN_PORT", "9002") or "9002")
    server = ThreadingHTTPServer((host, port), Handler)
    log.info("微信服务号回调启动 %s:%s path=%s", host, port, CALLBACK_PATH)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())