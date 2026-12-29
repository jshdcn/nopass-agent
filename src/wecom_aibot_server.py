#!/usr/bin/env python3
"""企业微信智能机器人 - 长连接（WebSocket）/ HTTP 回调双模式入口。

接入层只做三件事：解报文、把输入交给编排层、把动作执行出去。
决定说什么（命令路由、拼历史、调模型）全在编排层，本文件不知道业务。

模式由 WECOM_MODE 选择：ws（默认长连接）/ webhook（HTTP 回调）/ both。
HTTP 回调由统一 receive 入口按 /wecom 收口，本进程只监听本机内部回调端口。

主动推送端点：
  企微 SDK 的 send_message 必须在已认证的连接上发帧，而机器人只允许一条长连接，
  cron 起的进程既拿不到这条连接、也不能自己再连一条（会把这台服务的连接踢掉）。
  所以本进程在 /var/lib/nopass-agent/wecom.sock 上开一个极小的本地端点，
  由 deliver() 把「会话 ID + 文本」递进来，这里转成长连接上的帧发出去。
  HTTP 回调模式没有长连接，回复由本进程按回调里的 response_url 发送。

凭据（.env）：
  WECHAT_BOT_ID / WECHAT_BOT_SECRET   长连接专用（Secret 与回调版 Token/AESKey 不同）
  WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY  HTTP 回调验签解密
  WECOM_BOT_ID（可选，默认取 WECHAT_BOT_ID）     HTTP 回调模式 profile 映射标识
  AI_BASE_URL / AI_MODEL / AI_API_KEY 聊天模型配置

用法：python3 wecom_aibot_server.py
"""
import asyncio
import hashlib
import json
import os
import threading
import time

import requests
from dotenv import load_dotenv
from aibot import WSClient, WSClientOptions, generate_req_id

from config import load_config, profile_allows_shell, resolve_profile_config
from dedup import make_seen
from deliver import deliver
from orchestrator import on_choice, respond, texts
from receive import make_server
from wecom_card import build_confirm_card, parse_confirm_choice
from wecom_webhook import verify_inbound

# 渠道标识由各 adapter 自己声明（以后飞书 adapter 传「飞书」，微信 adapter 传「微信」）
CHANNEL = "企业微信"
CHANNEL_KEY = "wecom"
CALLBACK_PATH = "/wecom"

# 接入层自己防重投：body.msgid 是本次回调的唯一排重标志，只在本渠道去重用，
# 不上交编排层；headers.req_id 只用于回复时透传关联请求，不参与判重。
_seen = make_seen(lock=threading.Lock())

# 给 deliver() 用的本地推送端点
PUSH_SOCK = "/var/lib/nopass-agent/wecom.sock"



def _url_fp(value):
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:8] if value else ""


def _obs(event, **fields):
    print("[观测] " + event + " " + json.dumps(fields, ensure_ascii=False, separators=(",", ":")), flush=True)


def send_text(chat_id, text):
    """发送文本：本进程有 response_url 时直接发，否则回退长连接端点。"""
    via_url = _send_via_response_url(chat_id, text)
    if via_url is not None and via_url[0]:
        return True
    ok, detail = deliver(CHANNEL, chat_id, text)
    _obs("wecom_send_fallback", chat_id=chat_id, via_url=via_url is not None,
         via_url_error=(via_url[1] if via_url is not None else ""),
         fallback_ok=ok, fallback_detail=str(detail)[:240])
    if not ok:
        if via_url is not None:
            print(f"[企业微信] 发送失败: {via_url[1]}；长连接回退也失败: {detail}",
                  flush=True)
        else:
            print(f"[企业微信] 发送失败: {detail}", flush=True)
    return ok


# HTTP 回调里的 response_url 只在下发回调的那次报文里出现；本进程内存按
# chat_id 保存，供后续回复和主动推送使用。进程重启后等待下一条回调刷新。
_RESPONSE_URL_TTL = 24 * 60 * 60
_response_urls = {}
_response_urls_lock = threading.Lock()


def _put_response_url(chat_id, url):
    if not (chat_id and url):
        return
    with _response_urls_lock:
        _response_urls[str(chat_id)] = (
            str(url), time.time() + _RESPONSE_URL_TTL)


def _get_response_url(chat_id):
    if not chat_id:
        return ""
    with _response_urls_lock:
        item = _response_urls.get(str(chat_id))
        if not item:
            return ""
        url, expires_at = item
        if time.time() >= expires_at:
            _response_urls.pop(str(chat_id), None)
            return ""
        return url


def _post_via_response_url(chat_id, body):
    """用缓存里的 response_url 发消息体；没有 URL 返回 None。"""
    url = _get_response_url(chat_id)
    if not url:
        _obs("wecom_response_url_send", chat_id=chat_id,
             body_type=str((body or {}).get("msgtype") or ""), url_present=False,
             ok=False, errcode=None, elapsed_ms=0)
        return None
    started = time.time()
    result = None
    try:
        r = requests.post(url, json=body, timeout=12)
        try:
            data = r.json() or {}
        except ValueError:
            data = {}
        errcode = data.get("errcode", 0)
        if r.status_code != 200:
            result = (False, f"企业微信 response_url HTTP {r.status_code} {str(data)[:200]}", errcode)
        elif errcode not in (0, None):
            result = (False, f"企业微信 response_url 发送失败 errcode={errcode}", errcode)
        else:
            result = (True, "", errcode)
    except Exception as exc:
        result = (False, f"企业微信 response_url 发送异常：{exc}", None)
    ok, detail, errcode = result
    _obs("wecom_response_url_send", chat_id=chat_id,
         body_type=str((body or {}).get("msgtype") or ""), url_present=True,
         url_fp=_url_fp(url), ok=ok, errcode=errcode,
         detail=str(detail)[:240],
         elapsed_ms=int((time.time() - started) * 1000))
    return ok, detail

def _send_via_response_url(chat_id, text):
    """用缓存里的 response_url 发 markdown；没有 URL 返回 None。"""
    return _post_via_response_url(
        chat_id, {"msgtype": "markdown", "markdown": {"content": text}})


def _send_card(chat_id, card_body):
    """用缓存里的 response_url 发模板卡片；没有 URL 返回 None。"""
    return _post_via_response_url(chat_id, card_body)


def _dispatch_http_actions(chat_id, actions):
    """把编排层动作发回 HTTP 会话：文本走 markdown，确认走模板卡片。"""
    out = texts(actions)
    _obs("wecom_http_actions", chat_id=chat_id, action_count=len(actions),
         action_types=[str((a or {}).get("type") or "") for a in actions],
         text_len=len(out), text_preview=out[:500])
    if out:
        send_text(chat_id, out)
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            continue
        if kind == "confirm":
            try:
                body = build_confirm_card(action)
            except Exception as exc:
                print(f"[企业微信] 构造确认卡片失败: {exc}", flush=True)
                continue
            sent = _send_card(chat_id, body)
            if sent is None:
                print("[企业微信] 缺少 response_url，无法发送确认卡片",
                      flush=True)
            elif not sent[0]:
                print(f"[企业微信] 确认卡片发送失败: {sent[1]}", flush=True)
            continue
        print("[企业微信] 有未支持的动作，已跳过", flush=True)


def _http_ctx(event, profile, pcfg, bot_id, sender, chat_id):
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bot_id,
        "mock": False, "channel": CHANNEL, "chat_id": chat_id,
        "sender": sender, "allow_shell": profile_allows_shell(pcfg),
        "reply_text": event.get("reply_text") or "",
        "notify": lambda line: send_text(chat_id, line),
        "confirm_supported": True,
    }


def _process_http_event(event):
    """处理一条已验签的 HTTP 回调消息或卡片事件；在独立线程里跑。"""
    try:
        kind = event.get("kind") or "message"
        sender = (event.get("sender") or "").strip()
        chat_id = (event.get("chat_id") or "").strip()
        _obs("wecom_http_event", kind=kind, sender=sender, chat_id=chat_id,
             response_url_present=bool(event.get("response_url")),
             response_url_fp=_url_fp(event.get("response_url")),
             dedup_key=str(event.get("dedup_key") or ""),
             text_len=len(str(event.get("text") or "")),
             pid=str(event.get("pid") or ""))
        _put_response_url(chat_id, event.get("response_url") or "")
        if not (sender and chat_id):
            return
        msgid = event.get("dedup_key") or ""
        if not _seen.first_seen(msgid):
            return
        bot_id = (event.get("bot_id")
                  or os.getenv("WECOM_BOT_ID", "").strip()
                  or os.getenv("WECHAT_BOT_ID", "").strip())
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return
        ctx = _http_ctx(event, profile, pcfg, bot_id, sender, chat_id)
        if kind == "card_action":
            pid = str(event.get("pid") or "").strip()
            if not pid:
                return
            actions = on_choice(ctx, pid, bool(event.get("accept")))
        else:
            text = (event.get("text") or "").strip()
            if not text:
                return
            actions = respond(text, ctx)
        _dispatch_http_actions(chat_id, actions)
    except Exception as exc:
        print(f"[企业微信 HTTP] 处理异常: {exc}", flush=True)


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


async def _handle_push(reader, writer, client):
    """一次请求：一行 JSON 进，一行 JSON 出。"""
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=15)
        data = json.loads(line.decode() or "{}")
        chatid = data.get("chatid", "")
        text = data.get("text", "")
        if not (chatid and text):
            raise ValueError("缺少 chatid 或 text")
        via_url = await asyncio.to_thread(
            _send_via_response_url, chatid, text)
        if via_url is not None and via_url[0]:
            reply = {"ok": True}
        elif client is not None:
            await client.send_message(
                chatid, {"msgtype": "markdown", "markdown": {"content": text}}
            )
            reply = {"ok": True}
        elif via_url is not None:
            reply = {"ok": False, "error": via_url[1]}
        else:
            raise RuntimeError("没有可用 response_url，且长连接未就绪")
    except Exception as exc:
        reply = {"ok": False, "error": str(exc)}
    try:
        writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()


async def start_push_server(client):
    os.makedirs(os.path.dirname(PUSH_SOCK), exist_ok=True)
    try:
        os.unlink(PUSH_SOCK)
    except FileNotFoundError:
        pass
    server = await asyncio.start_unix_server(
        lambda r, w: _handle_push(r, w, client), path=PUSH_SOCK
    )
    os.chmod(PUSH_SOCK, 0o600)
    print(f"主动推送端点就绪：{PUSH_SOCK}", flush=True)
    return server


def _resolve_mode(raw):
    value = (raw or "").strip().lower()
    if value in ("", "ws", "websocket", "long", "long-connection", "长连接"):
        return "ws"
    if value in ("webhook", "callback", "http", "回调"):
        return "webhook"
    if value in ("both", "dual", "双模式"):
        return "both"
    return ""


def _ws_ctx(profile, pcfg, bot_id, sender, chat_id, notify, reply_text=""):
    return {
        "cfg": pcfg, "profile": profile, "bot_id": bot_id,
        "mock": False, "channel": CHANNEL, "chat_id": chat_id,
        "sender": sender, "allow_shell": profile_allows_shell(pcfg),
        "reply_text": reply_text,
        "notify": notify, "confirm_supported": True,
    }


def _ws_notify(ws_client, chat_id, loop):
    """把进度消息丢回事件循环发送，并等待结果。"""
    def notify(line):
        try:
            fut = asyncio.run_coroutine_threadsafe(
                ws_client.send_message(
                    chat_id, {"msgtype": "markdown", "markdown": {"content": line}}
                ),
                loop,
            )
            fut.result(timeout=30)
            return True
        except Exception as exc:
            print(f"[企业微信] 发送失败: {exc}", flush=True)
            return False
    return notify


async def _send_ws_actions(ws_client, frame, chat_id, actions):
    """把编排层动作发回长连接会话：文本走流式回复，确认走模板卡片。"""
    out = texts(actions)
    _obs("wecom_ws_send", chat_id=chat_id, has_frame=frame is not None,
         action_types=[str((a or {}).get("type") or "") for a in actions],
         text_len=len(out), text_preview=out[:500])
    cards = []
    for action in actions:
        kind = action.get("type")
        if kind == "text":
            continue
        if kind == "confirm":
            try:
                cards.append(build_confirm_card(action))
            except Exception as exc:
                print(f"[企业微信] 构造确认卡片失败: {exc}", flush=True)
            continue
        print("[企业微信] 有未支持的动作，已跳过", flush=True)
    if out:
        if frame is not None:
            await ws_client.reply_stream(
                frame, generate_req_id("stream"), out, True)
        else:
            await ws_client.send_message(
                chat_id, {"msgtype": "markdown", "markdown": {"content": out}})
    for idx, body in enumerate(cards):
        if frame is not None and not out and idx == 0:
            await ws_client.reply_template_card(frame, body["template_card"])
        else:
            await ws_client.send_message(chat_id, body)


def _run_ws_client(bot_id, secret, agent_name):
    ws_client = WSClient(
        WSClientOptions(
            bot_id=bot_id,
            secret=secret,
            max_reconnect_attempts=-1,  # 常驻：无限重连
        )
    )

    @ws_client.on("authenticated")
    def on_authenticated():
        print("已连接企业微信（长连接认证成功）。")

    @ws_client.on("disconnected")
    def on_disconnected(reason):
        print(f"连接断开：{reason}（将自动重连）")

    @ws_client.on("event.enter_chat")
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
    async def on_text(frame):
        body = frame.get("body", {})
        content = (body.get("text", {}) or {}).get("content", "") or ""
        content = content.strip()
        _obs("wecom_ws_inbound", kind="message",
             chattype=str(body.get("chattype") or ""),
             chatid_present=bool(body.get("chatid")),
             userid=str(((body.get("from") or {}).get("userid")) or ""),
             msgid=str(body.get("msgid") or ""),
             response_url_present=bool(body.get("response_url")),
             response_url_fp=_url_fp(body.get("response_url")),
             text_len=len(content))
        if not content:
            return
        # body.msgid 是本次回调唯一排重标志；重复投递直接回，不进编排层
        msgid = str(body.get("msgid") or "")
        if not _seen.first_seen(msgid):
            return
        # 只做单聊：会话 ID 就是对方 userid，与 deliver 的推送口径一致
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        # 拿不到用户身份（含平台测试/探活流量）不进任何 profile，按协议直接结束
        if not sender:
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return
        chat_id = sender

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
            _ws_notify(ws_client, chat_id, loop_now),
            reply_text=reply_text,
        )

        # respond() 内部同步调模型，丢线程避免卡住事件循环
        actions = await asyncio.to_thread(respond, content, ctx)
        await _send_ws_actions(ws_client, frame, chat_id, actions)

    @ws_client.on("event.template_card_event")
    async def on_card_event(frame):
        body = frame.get("body", {}) or {}
        event = body.get("event") or {}
        _obs("wecom_ws_inbound", kind="card_action",
             chattype=str(body.get("chattype") or ""),
             chatid_present=bool(body.get("chatid")),
             userid=str(((body.get("from") or {}).get("userid")) or ""),
             msgid=str(body.get("msgid") or ""),
             response_url_present=bool(body.get("response_url")),
             response_url_fp=_url_fp(body.get("response_url")),
             eventtype=str((event or {}).get("eventtype") or ""))
        pid, accept = parse_confirm_choice(event)
        if not pid:
            return
        # 事件帧同样按 msgid 排重；空 msgid 由 RecentSeen 直接放行
        msgid = str(body.get("msgid") or "")
        if not _seen.first_seen(msgid):
            return
        sender = ((body.get("from", {}) or {}).get("userid", "") or "").strip()
        if not sender:
            return
        profile, pcfg = resolve_profile_config(CHANNEL_KEY, bot_id, sender)
        if not profile:
            return
        # 与 on_text 一致：长连接只做单聊，会话 ID 就是对方 userid
        chat_id = sender
        loop_now = asyncio.get_running_loop()
        ctx = _ws_ctx(
            profile, pcfg, bot_id, sender, chat_id,
            _ws_notify(ws_client, chat_id, loop_now),
        )
        actions = await asyncio.to_thread(on_choice, ctx, pid, accept)
        await _send_ws_actions(ws_client, None, chat_id, actions)

    # 自己管事件循环：SDK 的 run() 不方便在同一条 loop 上再挂一个本地服务
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(ws_client.connect())
        loop.run_until_complete(start_push_server(ws_client))
        loop.run_forever()
    except KeyboardInterrupt:
        ws_client.disconnect()
    finally:
        try:
            os.unlink(PUSH_SOCK)
        except OSError:
            pass
        loop.close()


def main():
    load_dotenv("/etc/nopass-agent/env")
    mode = _resolve_mode(os.getenv("WECOM_MODE", "ws"))
    if not mode:
        print("WECOM_MODE 只支持 ws / webhook / both。")
        return 1

    bot_id = os.getenv("WECHAT_BOT_ID", "").strip()
    secret = os.getenv("WECHAT_BOT_SECRET", "").strip()
    if mode in ("ws", "both") and not (bot_id and secret):
        print("缺少 WECHAT_BOT_ID / WECHAT_BOT_SECRET，无法建立长连接。")
        return 1
    if mode in ("webhook", "both"):
        token = os.getenv("WECOM_BOT_TOKEN", "").strip()
        aes_key = os.getenv("WECOM_BOT_ENCODING_AES_KEY", "").strip()
        if not (token and aes_key):
            print("缺少 WECOM_BOT_TOKEN / WECOM_BOT_ENCODING_AES_KEY，"
                  "无法接收 HTTP 回调。")
            return 1

    cfg = load_config()
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)

    # 名字由配置注入（企微报文不含机器人名；AI_NAME 为空则不自我介绍名字）
    agent_name = os.getenv("AI_NAME", "").strip()

    if mode == "ws":
        _run_ws_client(bot_id, secret, agent_name)
        return 0

    if mode == "both":
        def _run_ws():
            try:
                _run_ws_client(bot_id, secret, agent_name)
            except Exception as exc:
                print(f"[企业微信] 长连接线程异常: {exc}", flush=True)

        threading.Thread(target=_run_ws, name="wecom-ws", daemon=True).start()

    if mode == "webhook":
        def _run_push_only():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            async def _serve_push():
                push_server = await start_push_server(None)
                await push_server.serve_forever()
            try:
                loop.run_until_complete(_serve_push())
            except Exception as exc:
                print(f"[企业微信] 主动推送端点异常: {exc}", flush=True)

        threading.Thread(target=_run_push_only, name="wecom-push",
                         daemon=True).start()

    host = os.getenv("WECOM_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("WECOM_WEBHOOK_PORT", "9004") or "9004")
    except ValueError:
        print("WECOM_WEBHOOK_PORT 不是合法端口。")
        return 1

    def _on_event(event):
        threading.Thread(target=_process_http_event, args=(event,),
                         daemon=True).start()

    server = make_webhook_server(host, port, _on_event)
    print(f"企业微信 HTTP 回调启动中 {host}:{port} path=/wecom mode={mode}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
