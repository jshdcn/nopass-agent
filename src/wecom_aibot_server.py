#!/usr/bin/env python3
"""企业微信智能机器人 - 长连接（WebSocket）/ HTTP 回调双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式必须由 WECOM_MODE 显式声明：webhook（HTTP 回调）/ ws（长连接）/ both。
未声明或取值无法识别时拒绝启动，代码不替运维选传输方式。
HTTP 回调由统一 receive 入口按 /wecom 收口，本进程只监听本机内部回调端口。

主动推送端点：
  企微 SDK 的 send_message 必须在已认证的连接上发帧，而机器人只允许一条长连接，
  cron 起的进程既拿不到这条连接、也不能自己再连一条（会把这台服务的连接踢掉）。
  所以本进程在 /var/lib/nopass-agent/wecom.sock 上开一个极小的本地端点，
  由 deliver() 把「会话 ID + 文本」递进来，这里转成长连接上的帧发出去。
  HTTP 回调模式没有长连接，回复由本进程按回调里的 response_url 发送；
  同一条 response_url 可能只允许成功一次，所以 HTTP 入站不推流式中间态，只回最终结果。

凭据（.env）：
  WECHAT_BOT_ID / WECHAT_BOT_SECRET   长连接专用（Secret 与回调版 Token/AESKey 不同）
  WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY  HTTP 回调验签解密
  WECOM_BOT_ID（可选，默认取 WECHAT_BOT_ID）     HTTP 回调模式 profile 映射标识
  AI_BASE_URL / AI_MODEL / AI_API_KEY 聊天模型配置

用法：python3 wecom_aibot_server.py
"""
import asyncio
import json
import logging
import os
import threading
import time

import requests
from dotenv import load_dotenv
from aibot import WSClient, WSClientOptions, generate_req_id

from config import load_config, profile_allows_shell, resolve_profile_config
from dedup import make_seen
from deliver import deliver
import orchestrator
from orchestrator import on_choice, respond, texts
from receive import make_server
from wecom_card import build_confirm_card, parse_confirm_choice
from wecom_webhook import verify_inbound

import logx

# 渠道标识由各 adapter 自己声明（以后飞书 adapter 传「飞书」，微信 adapter 传「微信」）
log = logging.getLogger("nopass.wecom")

CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"
CALLBACK_PATH = "/wecom"

# 接入层自己防重投：body.msgid 是本次回调的唯一排重标志，只在本渠道去重用，
# 不上交编排层；headers.req_id 只用于回复时透传关联请求，不参与判重。
_seen = make_seen(lock=threading.Lock())

# 给 deliver() 用的本地推送端点
PUSH_SOCK = "/var/lib/nopass-agent/wecom.sock"

# 实例级长连接：一个进程最多一条，连接凭据来自实例 env，不保存 bot 绑定表。
_WS_CLIENTS = {}


def _default_bot_id():
    if _WS_CLIENTS:
        return next(iter(_WS_CLIENTS))
    return (os.getenv("WECHAT_BOT_ID", "").strip()
            or os.getenv("WECOM_BOT_ID", "").strip())


def _log_outbound(transport, chat_id="", bot_id="", profile="", ok=False,
                  elapsed_ms=0, fallback=False, http_status=0, errcode="",
                  response_url="", error_type="", error=""):
    logx.log_event(
        "outbound_result", channel=CHANNEL_KEY,
        chat_id_fp=logx.fp(chat_id), bot_id_fp=logx.fp(bot_id),
        profile=profile, transport=transport, ok=bool(ok),
        fallback=bool(fallback), http_status=http_status,
        errcode=str(errcode) if errcode not in ("", None) else "",
        elapsed_ms=elapsed_ms,
        response_url_fp=logx.fp(response_url) if response_url else "",
        error_type=error_type,
        error=logx.safe_text(error) if error else "",
    )


def _post_response_url(url, body, chat_id="", bot_id="", profile=""):
    """只使用本条入站事件携带的 response_url，不读缓存、不换模式回退。"""
    started = time.time()
    http_status = 0
    errcode = ""
    et = ""
    detail = ""
    ok = False
    try:
        if not url:
            et = "MissingResponseUrl"
            detail = "缺少本条消息的 response_url"
            return False, detail
        try:
            r = requests.post(url, json=body, headers=logx.header(), timeout=12)
        except Exception as exc:
            et = logx.error_type(exc)
            detail = f"企业微信 response_url 发送异常：{exc}"
            return False, detail
        http_status = r.status_code
        try:
            data = r.json() or {}
        except ValueError:
            data = {}
        if r.status_code != 200:
            et = "HTTPError"
            detail = (
                f"企业微信 response_url HTTP {r.status_code} {str(data)[:200]}")
            return False, detail
        errcode = data.get("errcode", 0)
        if errcode not in (0, None):
            et = "WecomErrcode"
            detail = f"企业微信 response_url 发送失败 errcode={errcode}"
            return False, detail
        ok = True
        return True, ""
    finally:
        _log_outbound(
            "response_url", chat_id=chat_id, bot_id=bot_id, profile=profile,
            ok=ok, elapsed_ms=int((time.time() - started) * 1000),
            fallback=False, http_status=http_status, errcode=errcode,
            response_url=url or "", error_type=et, error=detail,
        )


def send_text(chat_id, text, bot_id=None, response_url=None, profile=""):
    """发文本。

    入站 HTTP 回调必须显式传本条 response_url，只走 URL，失败不回退长连接。
    主动推送（未传 response_url）才走本进程的长连接推送端点。
    """
    if response_url is not None:
        return _post_response_url(
            response_url,
            {"msgtype": "markdown", "markdown": {"content": text}},
            chat_id=chat_id, bot_id=bot_id or _default_bot_id(), profile=profile,
        )[0]
    bid = bot_id or _default_bot_id()
    ok, detail = deliver(CHANNEL, chat_id, text, bot_id=bid or None)
    return ok


def _send_card(chat_id, card_body, bot_id="", response_url=None, profile=""):
    """用本条 response_url 发模板卡片；没有 URL 返回 None，保持旧调用语义。"""
    if not response_url:
        return None
    return _post_response_url(
        response_url, card_body, chat_id=chat_id, bot_id=bot_id, profile=profile,
    )


def _dispatch_http_actions(chat_id, actions, bot_id="", response_url="", ctx=None):
    """把编排层动作发回 HTTP 会话：文本走 markdown，确认走模板卡片。"""
    profile = (ctx or {}).get("profile", "") if ctx is not None else ""
    out = texts(actions)
    if out:
        sent = _post_response_url(
            response_url,
            {"msgtype": "markdown", "markdown": {"content": out}},
            chat_id=chat_id, bot_id=bot_id, profile=profile,
        )
        if not sent[0]:
            if ctx is not None:
                orchestrator._record_undelivered(ctx, out)
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            continue
        if kind == "confirm":
            try:
                body = build_confirm_card(action)
            except Exception as exc:
                logx.log_event(
                    "error", channel=CHANNEL_KEY, profile=profile,
                    stage="wecom_card_build", error_type=logx.error_type(exc),
                    error=logx.safe_error(exc),
                )
                continue
            sent = _send_card(
                chat_id, body, bot_id, response_url=response_url, profile=profile,
            )
            if sent is None:
                logx.log_event("outbound_result", channel=CHANNEL_KEY, chat_id_fp=logx.fp(chat_id), bot_id_fp=logx.fp(bot_id), profile=profile, transport="response_url", ok=False, fallback=False, elapsed_ms=0, error_type="MissingResponseUrl", error="缺少本条消息的 response_url", level="warning", message=f"[企业微信] 缺少 response_url({bot_id})，无法发送确认卡片")
            continue
        logx.log_event("outbound_action", channel=CHANNEL_KEY, result="skipped", reason="unsupported_action", level="info", message="[企业微信] 有未支持的动作，已跳过")


def _http_ctx(event, profile, pcfg, bot_id, sender, chat_id):
    response_url = event.get("response_url") or ""
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bot_id,
        "mock": False, "channel": CHANNEL, "chat_id": chat_id,
        "sender": sender, "allow_shell": profile_allows_shell(pcfg),
        "trace_id": logx.current_trace_id(),
        "reply_text": event.get("reply_text") or "",
        # 同一条 response_url 可能只允许成功回复一次：不传 notify，
        # 让 /sys 等路径走一次性结果，最后由 _dispatch_http_actions 发一次最终回复。
        "confirm_supported": True,
    }


def _process_http_event_impl(event):
    """处理一条已验签的 HTTP 回调消息或卡片事件；在独立线程里跑。"""
    profile = ""
    try:
        kind = event.get("kind") or "message"
        sender = (event.get("sender") or "").strip()
        bot_id = (event.get("bot_id") or "").strip()
        chat_id = (event.get("chat_id") or "").strip()
        # 单聊 raw payload 没有 chatid：保留空值，sender 另存；回复只认本条 response_url。
        response_url = event.get("response_url") or ""
        msgid = event.get("dedup_key") or ""
        chat_fp = logx.fp(chat_id)
        sender_fp = logx.fp(sender)
        bot_fp = logx.fp(bot_id)
        msg_fp = logx.fp(msgid)
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind=kind,
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
            response_url_present=bool(response_url),
        )
        if not sender:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                result="missing_identity", reason="missing_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        if not _seen.first_seen(f"{bot_id}:{msgid}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return
        ctx = _http_ctx(event, profile, pcfg, bot_id, sender, chat_id)
        if kind == "card_action":
            pid = str(event.get("pid") or "").strip()
            if not pid:
                logx.log_event(
                    "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                    result="invalid_event", reason="missing_pid",
                    platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                    sender_fp=sender_fp, bot_id_fp=bot_fp,
                )
                return
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                result="accepted", reason="",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            actions = on_choice(ctx, pid, bool(event.get("accept")))
        else:
            text = (event.get("text") or "").strip()
            if not text:
                logx.log_event(
                    "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                    result="missing_text", reason="empty_text",
                    platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                    sender_fp=sender_fp, bot_id_fp=bot_fp,
                )
                return
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind=kind,
                result="accepted", reason="",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            actions = respond(text, ctx)
        _dispatch_http_actions(chat_id, actions, bot_id,
                               response_url=response_url, ctx=ctx)
    except Exception as exc:
        logx.log_event(
            "error", channel=CHANNEL_KEY, profile=profile, stage="wecom_http",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )


def _process_http_event(event):
    tid = (str(event.get("trace_id") or "").strip()
           or logx.current_trace_id() or logx.new_trace_id())
    token = logx.bind_trace(tid)
    try:
        _process_http_event_impl(event)
    finally:
        logx.reset_trace(token)


class _LocalManager:
    def names(self):
        return ["wecom"]

    def verify_inbound(self, connector, request):
        return verify_inbound(request)


def make_webhook_server(host="127.0.0.1", port=9004, on_event=None):
    """本机内部回调端口：由统一 receive 按 /wecom 转发。"""
    def _dispatch(connector, event):
        if on_event is not None:
            on_event(event)

    return make_server(
        (host, port), _LocalManager(), _dispatch,
        {CALLBACK_PATH: "wecom"},
    )


async def _handle_push(reader, writer):
    """一次请求：一行 JSON 进，一行 JSON 出。

    主动推送只走本进程实例级长连接；HTTP 入站的回复仍只走该条事件的 response_url。
    """
    token = None
    chatid = ""
    text = ""
    bot_id = ""
    outbound_logged = False
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=15)
        data = json.loads(line.decode() or "{}")
        trace_id = str(data.get("trace_id") or "").strip() or logx.new_trace_id()
        token = logx.bind_trace(trace_id)
        chatid = data.get("chatid", "")
        text = data.get("text", "")
        bot_id = str(data.get("bot_id") or "").strip()
        if not (chatid and text):
            raise ValueError("缺少 chatid 或 text")
        entry = None
        if bot_id:
            entry = _WS_CLIENTS.get(bot_id)
        elif len(_WS_CLIENTS) == 1:
            entry = next(iter(_WS_CLIENTS.values()))
        if entry is not None:
            loop, client = entry
            fut = asyncio.run_coroutine_threadsafe(
                client.send_message(
                    chatid,
                    {"msgtype": "markdown", "markdown": {"content": text}},
                ),
                loop,
            )
            started = time.time()
            try:
                await asyncio.to_thread(fut.result, 30)
            except Exception as exc:
                _log_outbound(
                    "websocket", chat_id=chatid, bot_id=bot_id,
                    ok=False, elapsed_ms=int((time.time() - started) * 1000),
                    error_type=logx.error_type(exc), error=logx.safe_error(exc),
                )
                outbound_logged = True
                raise
            _log_outbound(
                "websocket", chat_id=chatid, bot_id=bot_id,
                ok=True, elapsed_ms=int((time.time() - started) * 1000),
            )
            outbound_logged = True
            reply = {"ok": True}
        elif _WS_CLIENTS:
            raise RuntimeError(f"机器人 {bot_id} 没有长连接")
        else:
            raise RuntimeError("当前实例没有长连接，无法主动推送")
    except Exception as exc:
        if chatid and text and not outbound_logged:
            _log_outbound(
                "websocket", chat_id=chatid, bot_id=bot_id, ok=False,
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
        logx.log_event(
            "error", channel=CHANNEL_KEY, stage="wecom_socket",
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )
        reply = {"ok": False, "error": str(exc)}
    try:
        writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()
        if token is not None:
            logx.reset_trace(token)


async def start_push_server(client=None):
    """启动共享本地推送端点；client 参数仅为兼容旧调用保留。"""
    os.makedirs(os.path.dirname(PUSH_SOCK), exist_ok=True)
    try:
        os.unlink(PUSH_SOCK)
    except FileNotFoundError:
        pass
    server = await asyncio.start_unix_server(
        lambda r, w: _handle_push(r, w), path=PUSH_SOCK
    )
    os.chmod(PUSH_SOCK, 0o600)
    logx.log_event("service_lifecycle", channel=CHANNEL_KEY, component="push", transport="unix", state="ready", message=f"主动推送端点就绪：{PUSH_SOCK}")
    return server


def _run_push_server_thread():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def _serve_push():
        push_server = await start_push_server(None)
        await push_server.serve_forever()

    try:
        loop.run_until_complete(_serve_push())
    except Exception as exc:
        logx.log_event("error", channel=CHANNEL_KEY, stage="wecom_push_thread", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="warning", message=f"[企业微信] 主动推送端点异常: {exc}")


def _resolve_mode(raw):
    value = (raw or "").strip().lower()
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("ws", "websocket", "long", "long-connection", "长连接"):
        return "ws"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def _ws_ctx(profile, pcfg, bot_id, sender, chat_id, notify, reply_text=""):
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bot_id,
        "mock": False, "channel": CHANNEL, "chat_id": chat_id,
        "sender": sender, "allow_shell": profile_allows_shell(pcfg),
        "trace_id": logx.current_trace_id(),
        "reply_text": reply_text,
        "notify": notify, "confirm_supported": True,
    }


def _ws_notify(ws_client, chat_id, loop, bot_id="", profile=""):
    """把进度消息丢回事件循环发送，并等待结果。"""
    def notify(line):
        started = time.time()
        try:
            fut = asyncio.run_coroutine_threadsafe(
                ws_client.send_message(
                    chat_id, {"msgtype": "markdown", "markdown": {"content": line}}
                ),
                loop,
            )
            fut.result(timeout=30)
            _log_outbound(
                "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
                ok=True, elapsed_ms=int((time.time() - started) * 1000),
            )
            return True
        except Exception as exc:
            _log_outbound(
                "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
                ok=False, elapsed_ms=int((time.time() - started) * 1000),
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            return False
    return notify


async def _send_ws_actions(ws_client, frame, chat_id, actions, bot_id="",
                           profile=""):
    """把编排层动作发回长连接会话：文本走流式回复，确认走模板卡片。"""
    out = texts(actions)
    cards = []
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            continue
        if kind == "confirm":
            try:
                cards.append(build_confirm_card(action))
            except Exception as exc:
                logx.log_event(
                    "error", channel=CHANNEL_KEY, profile=profile,
                    stage="wecom_card_build", error_type=logx.error_type(exc),
                    error=logx.safe_error(exc),
                )
            continue
        logx.log_event("outbound_action", channel=CHANNEL_KEY, result="skipped", reason="unsupported_action", level="info", message="[企业微信] 有未支持的动作，已跳过")
    if out:
        started = time.time()
        try:
            if frame is not None:
                await ws_client.reply_stream(
                    frame, generate_req_id("stream"), out, True)
            else:
                await ws_client.send_message(
                    chat_id, {"msgtype": "markdown", "markdown": {"content": out}})
        except Exception as exc:
            _log_outbound(
                "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
                ok=False, elapsed_ms=int((time.time() - started) * 1000),
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            raise
        _log_outbound(
            "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
            ok=True, elapsed_ms=int((time.time() - started) * 1000),
        )
    for idx, body in enumerate(cards):
        started = time.time()
        try:
            if frame is not None and not out and idx == 0:
                await ws_client.reply_template_card(frame, body["template_card"])
            else:
                await ws_client.send_message(chat_id, body)
        except Exception as exc:
            _log_outbound(
                "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
                ok=False, elapsed_ms=int((time.time() - started) * 1000),
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            raise
        _log_outbound(
            "websocket", chat_id=chat_id, bot_id=bot_id, profile=profile,
            ok=True, elapsed_ms=int((time.time() - started) * 1000),
        )


def _trace_async(fn):
    """长连接每条回调独立生成 trace_id，退出后恢复上下文。"""
    async def wrapped(*args, **kwargs):
        token = logx.bind_trace(logx.new_trace_id())
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            logx.log_event(
                "error", channel=CHANNEL_KEY, stage=fn.__name__,
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            raise
        finally:
            logx.reset_trace(token)
    return wrapped


def _run_ws_client(bot_id, secret, agent_name, ws_bot_id=None):
    ws_client = WSClient(
        WSClientOptions(
            bot_id=ws_bot_id or bot_id,
            secret=secret,
            max_reconnect_attempts=-1,  # 常驻：无限重连
        )
    )

    @ws_client.on("authenticated")
    def on_authenticated():
        logx.log_event("service_lifecycle", channel=CHANNEL_KEY, transport="ws", state="connected", message=f"已连接企业微信（长连接认证成功） bot_id={bot_id}。")

    @ws_client.on("disconnected")
    def on_disconnected(reason):
        logx.log_event("service_lifecycle", channel=CHANNEL_KEY, transport="ws", state="disconnected", reason=str(reason), message=f"连接断开({bot_id})：{reason}（将自动重连）")

    @ws_client.on("event.enter_chat")
    @_trace_async
    async def on_enter_chat(frame):
        body = frame.get("body", {}) or {}
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        profile, pcfg = (resolve_profile_config(CHANNEL_KEY, bot_id, sender)
                         if sender else ("", {}))
        name = (pcfg.get("AI_NAME") or agent_name or "").strip()
        who = f"我是「{name}」，" if name else ""
        # 没映射或当前 profile 没开 allow_shell 时不提 /sys 通道
        hint = ("输入 /sys help 可查看系统命令。"
                if profile and profile_allows_shell(pcfg) else "")
        await ws_client.reply_welcome(frame, {
            "msgtype": "text",
            "text": {"content": f"你好，{who}一个通用聊天助手，随便聊。{hint}"},
        })

    @ws_client.on("message.text")
    @_trace_async
    async def on_text(frame):
        body = frame.get("body", {}) or {}
        logx.log_event(
            "inbound_received", channel=CHANNEL_KEY,
            method="websocket", path="message.text", body_bytes=0,
        )
        content = (body.get("text", {}) or {}).get("content", "") or ""
        content = content.strip()
        msgid = str(body.get("msgid") or "")
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        # 只做单聊：会话 ID 就是对方 userid，与 deliver 的推送口径一致
        chat_id = sender
        msg_fp = logx.fp(msgid)
        chat_fp = logx.fp(chat_id)
        sender_fp = logx.fp(sender)
        bot_fp = logx.fp(bot_id)
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="message",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
            response_url_present=False,
        )
        if not content:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_text", reason="empty_text",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        # body.msgid 是本次回调唯一排重标志；重复投递直接回，不进编排层
        if not _seen.first_seen(f"{bot_id}:{msgid}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        # 拿不到用户身份（含平台测试/探活流量）不进任何 profile，按协议直接结束
        if not sender:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="missing_identity", reason="missing_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return

        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="message",
            result="accepted", reason="",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
        )
        # 引用消息：quote 内嵌被引用正文（文本优先）；无正文时不猜内容，不传 ID
        quote = body.get("quote", {}) or {}
        reply_text = ""
        quote_text = quote.get("text", {}) or {}
        if isinstance(quote_text, dict):
            reply_text = (quote_text.get("content") or "").strip()

        # 进度回报：编排层的心跳跑在别的线程，必须回到本事件循环再发帧
        loop_now = asyncio.get_running_loop()
        ctx = _ws_ctx(
            profile, pcfg, bot_id, sender, chat_id,
            _ws_notify(ws_client, chat_id, loop_now, bot_id=bot_id, profile=profile),
            reply_text=reply_text,
        )

        # respond() 内部同步调模型，丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, content, ctx)
        await _send_ws_actions(
            ws_client, frame, chat_id, actions, bot_id=bot_id, profile=profile,
        )

    @ws_client.on("event.template_card_event")
    @_trace_async
    async def on_card_event(frame):
        body = frame.get("body", {}) or {}
        logx.log_event(
            "inbound_received", channel=CHANNEL_KEY,
            method="websocket", path="template_card_event", body_bytes=0,
        )
        event = body.get("event") or {}
        pid, accept = parse_confirm_choice(event)
        msgid = str(body.get("msgid") or "")
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        # 与 on_text 一致：长连接只做单聊，会话 ID 就是对方 userid
        chat_id = sender
        msg_fp = logx.fp(msgid)
        chat_fp = logx.fp(chat_id)
        sender_fp = logx.fp(sender)
        bot_fp = logx.fp(bot_id)
        logx.log_event(
            "inbound_normalized", channel=CHANNEL_KEY, event_kind="card_action",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
            response_url_present=False,
        )
        if not pid:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="invalid_event", reason="missing_pid",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        # 事件帧同样按 msgid 排重；空 msgid 由 RecentSeen 直接放行
        if not _seen.first_seen(f"{bot_id}:{msgid}"):
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="duplicate", reason="dedup",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        if not sender:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="missing_identity", reason="missing_sender",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp, bot_id_fp=bot_fp,
            )
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            logx.log_event(
                "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
                result="profile_missing", reason="profile_not_mapped",
                platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
                sender_fp=sender_fp, bot_id_fp=bot_fp,
            )
            return
        logx.log_event(
            "dispatch_result", channel=CHANNEL_KEY, event_kind="card_action",
            result="accepted", reason="",
            platform_msg_id_fp=msg_fp, chat_id_fp=chat_fp,
            sender_fp=sender_fp, bot_id_fp=bot_fp,
        )
        loop_now = asyncio.get_running_loop()
        ctx = _ws_ctx(
            profile, pcfg, bot_id, sender, chat_id,
            _ws_notify(ws_client, chat_id, loop_now, bot_id=bot_id, profile=profile),
        )
        actions = await asyncio.to_thread(on_choice, ctx, pid, accept)
        await _send_ws_actions(
            ws_client, None, chat_id, actions, bot_id=bot_id, profile=profile,
        )

    # 自己管事件循环：SDK 的 run() 不方便在同一条 loop 上再挂一个本地服务
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _WS_CLIENTS[bot_id] = (loop, ws_client)
    try:
        loop.run_until_complete(ws_client.connect())
        loop.run_forever()
    except KeyboardInterrupt:
        ws_client.disconnect()
    except Exception as exc:
        logx.log_event("error", channel=CHANNEL_KEY, stage="wecom_ws_thread", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="warning", message=f"[企业微信] 长连接线程异常({bot_id}): {exc}")
    finally:
        cur = _WS_CLIENTS.get(bot_id)
        if cur and cur[0] is loop:
            _WS_CLIENTS.pop(bot_id, None)
        loop.close()


def _load_runtime():
    """实例级模式和长连接凭据；不从 bot 文件读传输方式。

    """
    mode = _resolve_mode(os.getenv("WECOM_MODE", ""))
    if not mode:
        raise RuntimeError(
            "未设置或无法识别的 WECOM_MODE：请在 /etc/nopass-agent/env "
            "显式声明 webhook / ws / both")
    ws_id = os.getenv("WECHAT_BOT_ID", "").strip()
    ws_secret = os.getenv("WECHAT_BOT_SECRET", "").strip()
    if mode in ("ws", "both") and not (ws_id and ws_secret):
        raise RuntimeError(
            "企业微信开启长连接但缺少 WECHAT_BOT_ID / WECHAT_BOT_SECRET")
    if mode in ("webhook", "both"):
        token = os.getenv("WECOM_BOT_TOKEN", "").strip()
        aes_key = os.getenv("WECOM_BOT_ENCODING_AES_KEY", "").strip()
        if not (token and aes_key):
            raise RuntimeError(
                "企业微信开启 Webhook 但缺少 "
                "WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY；"
                "如需长连接请显式设置 WECOM_MODE=ws")
    return mode, ws_id or os.getenv("WECOM_BOT_ID", "").strip()


def main():
    load_dotenv("/etc/nopass-agent/env")
    logx.setup()
    try:
        mode, ws_bot_id = _load_runtime()
    except RuntimeError as exc:
        logx.log_event("service_config", channel=CHANNEL_KEY, result="invalid", reason="runtime", error_type=logx.error_type(exc), level="warning", message=f"{exc}，无法启动企业微信连接器。")
        return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        logx.log_event("plugin_lifecycle", phase="init", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="warning", message=f"[插件] 初始化失败：{exc}")

    agent_name = os.getenv("AI_NAME", "").strip()
    need_ws = mode in ("ws", "both")
    need_webhook = mode in ("webhook", "both")

    if need_ws:
        secret = os.getenv("WECHAT_BOT_SECRET", "").strip()
        logx.spawn(_run_push_server_thread, name="wecom-push").start()
        logx.spawn(
            _run_ws_client, ws_bot_id, secret, agent_name, ws_bot_id,
            name=f"wecom-ws-{ws_bot_id}",
        ).start()

    if not need_webhook:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        return 0

    host = os.getenv("WECOM_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("WECOM_WEBHOOK_PORT", "9004") or "9004")
    except ValueError:
        logx.log_event("service_config", channel=CHANNEL_KEY, result="invalid", reason="port_invalid", level="warning", message="WECOM_WEBHOOK_PORT 不是合法端口。")
        return 1

    def _on_event(event):
        logx.spawn(_process_http_event, event, name="wecom-http").start()

    server = make_webhook_server(host, port, _on_event)
    logx.log_event("service_lifecycle", channel=CHANNEL_KEY, transport="webhook", state="started", mode=mode, message=f"企业微信 HTTP 回调启动中 {host}:{port} path=/wecom mode={mode}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
