"""webhook 模式的进程内连接器适配。

实例级 MODE 为 webhook 时，连接器不需要常驻：宿主 receive 进程直接调用渠道
的验签纯函数并把已验签事件交回渠道业务处理。MODE 为长连接或 both 时仍走本机
HTTP 转发给常驻连接器进程，行为与之前完全一致。

三条约束：
1. 导入全部延迟到首次调用，宿主启动时不加载任何长连接 SDK；
2. 验签只依赖各渠道的 *_webhook 纯模块（cryptography + 标准库），不碰 SDK；
3. 渠道模块的全局状态（cfg / agent_name）在首次业务处理前按需补齐，不覆盖已有值。
"""
import importlib
import logging
import os

ENV_PATH = "/etc/nopass-agent/env"
log = logging.getLogger("nopass.webhook")

# 渠道 -> 纯验签模块（无长连接 SDK 依赖）
WEBHOOK_MODULES = {
    "feishu": "feishu_webhook",
    "dingtalk": "dingtalk_webhook",
    "wecom": "wecom_webhook",
}

# 渠道 -> 业务处理模块（含长连接 SDK，仅在事件到达时才被导入）
SERVER_MODULES = {
    "feishu": "feishu_ws_server",
    "dingtalk": "dingtalk_stream_server",
    "wecom": "wecom_aibot_server",
}

# 渠道 -> 实例级模式环境变量
MODE_ENV = {
    "feishu": "FEISHU_MODE",
    "dingtalk": "DINGTALK_MODE",
    "wecom": "WECOM_MODE",
}

WEBHOOK_VALUES = {"webhook", "callback", "http", "回调"}
LONG_VALUES = {"ws", "websocket", "long", "long-connection", "长连接", "stream"}
BOTH_VALUES = {"both", "dual", "双模式"}


def _env(key, default=""):
    value = (os.environ.get(key) or "").strip()
    if value:
        return value
    try:
        from dotenv import dotenv_values
        return (dotenv_values(ENV_PATH).get(key) or default).strip()
    except Exception:
        return default


def resolve_mode(raw):
    """把实例级 MODE 取值归一成 webhook / long / both，无法识别返回空串。

    取值集合与各连接器的 _resolve_mode 保持一致，避免两处规则漂移。
    """
    value = (raw or "").strip().lower()
    if value in WEBHOOK_VALUES:
        return "webhook"
    if value in LONG_VALUES:
        return "long"
    if value in BOTH_VALUES:
        return "both"
    return ""


def mode_of(channel):
    key = MODE_ENV.get(channel)
    if not key:
        return ""
    return resolve_mode(_env(key, ""))


def inline_enabled(channel):
    """该渠道是否由宿主进程内处理回调（MODE=webhook 且验签模块已安装）。"""
    if not WEBHOOK_MODULES.get(channel):
        return False
    if mode_of(channel) != "webhook":
        return False
    return _module_file(WEBHOOK_MODULES[channel]) is not None


def _module_file(name):
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, name + ".py")
    return path if os.path.isfile(path) else None


def load_webhook(channel):
    name = WEBHOOK_MODULES.get(channel)
    if not name:
        raise RuntimeError(f"渠道 {channel} 没有进程内验签模块")
    return importlib.import_module(name)


def load_server(channel):
    name = SERVER_MODULES.get(channel)
    if not name:
        raise RuntimeError(f"渠道 {channel} 没有业务处理模块")
    module = importlib.import_module(name)
    prepare(module)
    return module


def prepare(module):
    """补齐渠道模块的全局状态：已有值不动，避免覆盖连接器进程里的初始化结果。"""
    try:
        if hasattr(module, "cfg") and not getattr(module, "cfg"):
            from config import load_config
            module.cfg = load_config()
    except Exception as exc:
        log.warning("webhook 适配补齐 cfg 失败：%s", exc)
    try:
        if hasattr(module, "agent_name") and not getattr(module, "agent_name"):
            module.agent_name = os.getenv("AI_NAME", "").strip()
    except Exception:
        pass


def verify(channel, request):
    """进程内验签：返回与连接器 HTTP 应答同构的 {status, headers, body, events}。"""
    module = load_webhook(channel)
    fn = getattr(module, "verify_inbound", None)
    if not callable(fn):
        raise RuntimeError(f"{WEBHOOK_MODULES[channel]} 缺少 verify_inbound")
    return fn(request)


DISPATCH_ATTRS = ("_process_http_event", "process_http_event")


def dispatch(channel, event):
    """把一条已验签事件交回渠道业务处理（回复、卡片、去重都在那边）。"""
    module = load_server(channel)
    handler = None
    for attr in DISPATCH_ATTRS:
        candidate = getattr(module, attr, None)
        if callable(candidate):
            handler = candidate
            break
    if handler is None:
        raise RuntimeError(f"{SERVER_MODULES[channel]} 缺少事件处理入口")
    handler(event)


def status():
    """当前各渠道的接手方式，用于启动日志与排查。"""
    result = {}
    for channel in MODE_ENV:
        mode = mode_of(channel)
        if mode == "webhook" and inline_enabled(channel):
            result[channel] = "inline"
        elif mode == "webhook":
            result[channel] = "webhook-missing-module"
        else:
            result[channel] = "process"
    return result
