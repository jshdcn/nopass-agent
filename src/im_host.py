#!/usr/bin/env python3
"""NoPass 宿主常驻进程：统一接收 IM 回调并编排回复。

只有这一个进程常驻。连接器插件按需临时拉起，完成 verify_inbound / send
即退出；不监听端口、不维持任何长连接。
"""
import logging
import os
import queue
import threading

from config import (
    delete_profile,
    ensure_profile,
    load_profile_config,
    profile_allows_shell,
    resolve_profile_config,
)
from connector_runtime import (
    ConnectorManager,
    get_connector_manager,
    set_connector_manager,
)
from dedup import make_seen
from orchestrator import on_choice, purge_session, respond
from profile_memory import clear_profile_memory
from receive import filter_routes, make_server

log = logging.getLogger("nopass.im_host")

DEFAULT_ROUTES = {
    "/lark": "feishu",
    "/dingtalk": "dingtalk",
    "/wecom": "wecom",
    "/wechat": "wechat-service",
}
CHANNEL_NAMES = {
    "feishu": "飞书",
    "dingtalk": "钉钉",
    "wecom": "企业微信",
    "wechat-service": "微信服务号",
}
WORKERS = int(os.environ.get("NOPASS_RECEIVE_WORKERS", "4") or "4")

_seen = {}
_seen_lock = threading.Lock()


def parse_routes(raw=None):
    raw = (raw if raw is not None else os.environ.get("CONNECTOR_ROUTES", "")).strip()
    if not raw:
        return dict(DEFAULT_ROUTES)
    routes = {}
    for item in raw.replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            path, connector = item.split("=", 1)
        elif ":" in item:
            path, connector = item.rsplit(":", 1)
        else:
            continue
        path = path.strip()
        connector = connector.strip()
        if path and connector:
            if not path.startswith("/") and connector.startswith("/"):
                path, connector = connector, path
            if not path.startswith("/"):
                path = "/" + path
            routes[path] = connector
    return routes or dict(DEFAULT_ROUTES)


def _seen_for(connector):
    with _seen_lock:
        seen = _seen.get(connector)
        if seen is None:
            seen = make_seen(lock=threading.Lock())
            _seen[connector] = seen
        return seen


def _dedup(connector, event):
    key = event.get("dedup_key")
    if not key:
        return True
    return _seen_for(connector).first_seen(str(key))


def _context(manager, connector, event, profile, pcfg):
    channel = event.get("channel") or CHANNEL_NAMES.get(connector, connector)
    channel_key = event.get("channel_key") or connector
    chat_id = str(event.get("chat_id") or "")
    sender = str(event.get("sender") or "")
    # 微信服务号整体不开放 shell，与 profile 配置无关（沿用既有渠道硬约束）
    allow_shell = bool(profile_allows_shell(pcfg)) and channel_key != "wechat-service"

    def notify(line):
        return manager.deliver(channel, chat_id, line)[0]

    return {
        "cfg": pcfg,
        "profile": profile,
        "bot_id": str(event.get("bot_id") or ""),
        "mock": False,
        "channel": channel,
        "chat_id": chat_id,
        "sender": sender,
        "allow_shell": allow_shell,
        "reply_text": str(event.get("reply_text") or ""),
        "notify": notify,
        "confirm_supported": bool(event.get("confirm_supported")),
    }


def _send_actions(manager, connector, event, actions):
    channel = event.get("channel") or CHANNEL_NAMES.get(connector, connector)
    chat_id = str(event.get("chat_id") or "")
    sender = str(event.get("sender") or "")
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        if action.get("type") == "text" and not action.get("text"):
            continue
        ok, detail = manager.deliver_action(
            channel, chat_id, action, sender=sender)
        if not ok:
            log.warning("动作发送失败 connector=%s type=%s: %s",
                        connector, action.get("type"), detail)


def handle_event(connector, event, manager=None):
    if not isinstance(event, dict):
        return
    manager = manager if manager is not None else get_connector_manager()
    event = dict(event)
    event.setdefault("channel", CHANNEL_NAMES.get(connector, connector))
    event.setdefault("channel_key", connector)
    if not _dedup(connector, event):
        return
    kind = event.get("kind") or ""
    channel_key = event.get("channel_key") or connector
    chat_id = str(event.get("chat_id") or "")
    sender = str(event.get("sender") or "")
    bot_id = str(event.get("bot_id") or "")

    if kind == "subscribe":
        if sender:
            profile = ensure_profile(channel_key, bot_id, sender)
            log.info("关注事件 connector=%s profile=%s", connector, profile or "（未创建）")
        return

    if kind == "unsubscribe":
        if sender:
            removed = delete_profile(channel_key, bot_id, sender)
            for profile in removed:
                if not purge_session(profile, event["channel"], chat_id):
                    log.warning("取关清理：历史存储未删除 profile=%s", profile)
                if profile.startswith("auto-") and not clear_profile_memory(profile):
                    log.warning("取关清理：长期记忆未删除 profile=%s", profile)
            log.info("取关事件已清理 profile 数=%s", len(removed))
        return

    if not sender:
        return

    if kind == "card_action":
        profile, pcfg = resolve_profile_config(channel_key, bot_id, sender)
        if not profile:
            return
        ctx = _context(manager, connector, event, profile, pcfg)
        pid = event.get("pid")
        if not isinstance(pid, str) or not pid:
            return
        try:
            actions = on_choice(ctx, pid, bool(event.get("accept")))
            _send_actions(manager, connector, event, actions)
        except Exception as exc:
            log.exception("卡片回传处理异常 connector=%s: %s", connector, exc)
        return

    if kind != "message":
        return
    text = str(event.get("text") or "").strip()
    if not text:
        return
    # 所有渠道统一走宿主自动建 profile 规则：PROFILE_AUTO_CREATE 没开就只查映射
    profile = ensure_profile(channel_key, bot_id, sender)
    if not profile:
        log.info("未命中 profile connector=%s sender=%s", connector, sender)
        return
    pcfg = load_profile_config(profile)
    ctx = _context(manager, connector, event, profile, pcfg)
    try:
        actions = respond(text, ctx)
        _send_actions(manager, connector, event, actions)
    except Exception as exc:
        log.exception("消息处理异常 connector=%s: %s", connector, exc)


class EventWorkers:
    def __init__(self, manager, count=WORKERS):
        self.manager = manager
        self.queue = queue.Queue()
        self.threads = []
        for index in range(max(1, int(count or 1))):
            thread = threading.Thread(
                target=self._loop, name=f"nopass-event-{index}", daemon=True)
            thread.start()
            self.threads.append(thread)

    def put(self, connector, event):
        self.queue.put_nowait((connector, event))

    def _loop(self):
        while True:
            connector, event = self.queue.get()
            try:
                handle_event(connector, event, manager=self.manager)
            except Exception as exc:
                log.exception("事件处理异常 connector=%s: %s", connector, exc)
            finally:
                self.queue.task_done()


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
    )
    manager = ConnectorManager()
    set_connector_manager(manager)
    log.info("连接器插件: %s", ", ".join(manager.names()) or "无")
    workers = EventWorkers(manager)

    def enqueue(connector, event):
        workers.put(connector, event)

    host = os.environ.get("NOPASS_RECEIVE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("NOPASS_RECEIVE_PORT", "9000") or "9000")
    routes = filter_routes(parse_routes(), manager)
    server = make_server((host, port), manager, enqueue, routes)
    log.info("统一入站启动 %s:%s routes=%s", host, port, routes)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
