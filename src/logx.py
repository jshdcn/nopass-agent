"""统一观测日志基础模块。

只提供 trace_id 与日志记录/脱敏能力，不预设事件名或业务字段：
- 一轮处理一个 trace_id，可通过 event/ctx/队列任务显式透传；
- ContextVar 只用于同进程、同线程内自动取 trace_id；
- 标准 logging 与 log_event 都输出单行 JSON 到 stdout；
- 业务旧日志通过 log_event 统一接管，保留原 message 文本与业务字段；
- 凭据类字段和 URL 自动转成 <key>_fp 指纹；业务标识由调用方用 fp() 处理；
- 异常文本经 safe_error 清洗。
"""
import contextvars
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
from collections import deque

TRACE_HEADER = "X-Trace-Id"
TRACE_ENV = "NOPASS_TRACE_ID"

MAX_FIELD_CHARS = 256
MAX_LINE_CHARS = 4096
RATE_LIMIT = 300
RATE_WINDOW = 60.0

TRACE_ID = contextvars.ContextVar("nopass_trace_id", default="")
_FALLBACK_TRACE_ID = contextvars.ContextVar("nopass_fallback_trace_id", default="")

# 凭据和 URL 字段：调用方传了这些键时，日志里不落原文，只落 <key>_fp；业务标识由调用方用 fp() 自行脱敏。
SENSITIVE_KEYS = frozenset({
    "response_url", "session_webhook", "webhook_url", "callback_url", "url", "uri",
    "token", "access_token", "refresh_token", "secret", "app_secret",
    "client_secret", "password", "passwd", "authorization", "api_key",
    "apikey",
})

_TRACE_RE = re.compile(r"^[0-9a-f]{6,32}$")
_URL_RE = re.compile(r'https?://[^\s"\'<>]+')
_KEY_VALUE_RE = re.compile(
    r'(?i)(\b(?:access_token|refresh_token|token|key|secret|password|passwd|'
    r'app_secret|client_secret|authorization|api_key|signature|sig)\b\s*[=:]\s*)'
    r'([^\s&,"\'<>]+)'
)
_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/\-=]+')


def fp(value):
    """业务字段短指纹：8 位十六进制 sha256；空值返回空串。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, (dict, list, tuple)):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    else:
        text = str(value)
        if not text:
            return ""
        raw = text.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:8]


obs_fp = fp


def new_trace_id():
    """每轮随机生成 12 位十六进制 trace_id，不复用上游报文 ID。"""
    return secrets.token_hex(6)


def current_trace_id():
    return TRACE_ID.get()


def _ensure_trace_value(trace_id=None):
    tid = str(trace_id or "").strip()
    if tid:
        return tid
    tid = TRACE_ID.get()
    if tid:
        return tid
    # 未进入任何 trace_scope 的零散日志（例如本地直调/启动日志）用上下文内
    # 稳定 fallback，不让日志函数反过来污染真实链路的 current_trace_id。
    tid = _FALLBACK_TRACE_ID.get()
    if tid:
        return tid
    tid = new_trace_id()
    _FALLBACK_TRACE_ID.set(tid)
    return tid


def ensure_trace_id(trace_id=None):
    """返回可用 trace_id；缺失时生成一次并绑定到当前上下文。"""
    tid = str(trace_id or "").strip()
    if not tid:
        tid = TRACE_ID.get()
    if not tid:
        tid = new_trace_id()
        TRACE_ID.set(tid)
    return tid


def bind_trace(trace_id=None):
    """把 trace_id 绑定到当前上下文，返回 token，供 reset_trace 恢复。"""
    tid = str(trace_id or "").strip() or TRACE_ID.get() or new_trace_id()
    return TRACE_ID.set(tid)


def reset_trace(token):
    TRACE_ID.reset(token)


def reset(token):
    """reset_trace 的短别名。"""
    TRACE_ID.reset(token)


@contextlib.contextmanager
def trace_scope(trace_id=None):
    """在作用域内绑定 trace_id，退出时恢复原上下文。"""
    tid = str(trace_id or "").strip() or TRACE_ID.get() or new_trace_id()
    token = TRACE_ID.set(tid)
    try:
        yield tid
    finally:
        TRACE_ID.reset(token)


def _header_lookup(headers, name):
    if not headers:
        return ""
    try:
        items = headers.items()
    except AttributeError:
        try:
            items = headers
        except Exception:
            return ""
    target = str(name).lower()
    for key, value in items:
        if str(key).lower() == target:
            if isinstance(value, (list, tuple)):
                return str(value[0]) if value else ""
            return str(value or "")
    return ""


def header(trace_id=None):
    """出站 HTTP 头：返回携带当前 trace_id 的请求头；无上下文时用临时值，不污染 trace 状态。"""
    tid = str(trace_id or "").strip() or current_trace_id() or _ensure_trace_value()
    return {TRACE_HEADER: tid}


def trace_id_from_headers(headers=None):
    """只读取入站 X-Trace-Id（大小写不敏感），不生成、不修改上下文。"""
    return _header_lookup(headers, TRACE_HEADER)


def bind_headers(headers=None, trace_id=None):
    """入站 HTTP 头：读取 X-Trace-Id（大小写不敏感），缺失则生成并绑定。

    返回 reset_trace 所需的 token，调用方应在请求处理结束后 reset_trace(token)。
    """
    tid = str(trace_id or "").strip() or trace_id_from_headers(headers)
    if not tid:
        tid = new_trace_id()
    return TRACE_ID.set(tid)


def spawn(target, /, *args, name=None, daemon=True, **kwargs):
    """跨线程派发：复制当前上下文，子线程自动继承 trace_id。"""
    ctx = contextvars.copy_context()
    return threading.Thread(
        target=ctx.run,
        args=(target, *args),
        kwargs=kwargs,
        name=name,
        daemon=daemon,
    )


def enqueue(queue, item):
    """把任务放进常驻队列，并显式带上 trace_id；返回任务副本。"""
    tid = ensure_trace_id()
    if isinstance(item, dict):
        task = dict(item)
        task["trace_id"] = tid
    else:
        # 非 dict 协议没有字段可挂，保持原样入队。
        task = item
    queue.put(task)
    return task


def _truncate(value, limit=MAX_FIELD_CHARS):
    text = str(value)
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + "…"


def safe_text(value, limit=240, single_line=True):
    """清洗普通错误文本：去 URL query、token/Authorization、截断。"""
    if value is None:
        return ""
    text = str(value)
    text = _URL_RE.sub("[url]", text)
    text = _KEY_VALUE_RE.sub(lambda m: m.group(1) + "[redacted]", text)
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    if single_line:
        text = text.replace("\r", " ").replace("\n", " ")
    if len(text) > limit:
        text = text[: max(limit - 1, 0)] + "…"
    return text


def safe_error(exc):
    """异常转安全文本：固定带 exception 类名，不落原始 URL/query/token。"""
    if isinstance(exc, BaseException):
        name = type(exc).__name__
        msg = safe_text(str(exc))
    else:
        name = type(exc).__name__
        msg = safe_text(str(exc))
    return f"{name}: {msg}" if msg else name


def error_type(exc):
    return type(exc).__name__ if isinstance(exc, BaseException) else type(exc).__name__


class _RateLimiter:
    def __init__(self, limit=RATE_LIMIT, window=RATE_WINDOW):
        self.limit = int(limit)
        self.window = float(window)
        self._lock = threading.Lock()
        self._hits = {}
        self._suppressed = {}

    def allow(self, key, error=False):
        if error:
            return True, 0
        now = time.time()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                q = deque()
                self._hits[key] = q
            cutoff = now - self.window
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                self._suppressed[key] = self._suppressed.get(key, 0) + 1
                return False, 0
            q.append(now)
            suppressed = self._suppressed.pop(key, 0)
            return True, suppressed


_LIMITER = _RateLimiter()


def _sanitize_value(key, value):
    if isinstance(value, BaseException):
        return safe_error(value)
    if isinstance(value, dict):
        nested = _sanitize_fields(value)
        text = json.dumps(nested, ensure_ascii=False, separators=(",", ":"), default=str)
        return nested if len(text) <= MAX_FIELD_CHARS else _truncate(text)
    if isinstance(value, (list, tuple)):
        nested = [_sanitize_value(key, item) for item in value]
        text = json.dumps(nested, ensure_ascii=False, separators=(",", ":"), default=str)
        return nested if len(text) <= MAX_FIELD_CHARS else _truncate(text)
    if isinstance(value, str):
        if key == "message":
            return safe_text(value, MAX_FIELD_CHARS, single_line=False)
        return safe_text(value, MAX_FIELD_CHARS)
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return str(value)
        return value
    return _truncate(safe_text(str(value), MAX_FIELD_CHARS))


def _sanitize_fields(fields):
    clean = {}
    for key, value in fields.items():
        k = str(key)
        if k in SENSITIVE_KEYS:
            clean[k + "_fp"] = fp(value)
            continue
        clean[k] = _sanitize_value(k, value)
    return clean


def _fit_line(prefix, payload):
    """保证单行 JSON 且总长度不超过 MAX_LINE_CHARS；超长时优先保留基础字段。"""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    line = prefix + text
    if len(line) <= MAX_LINE_CHARS:
        return line
    # 先保留 trace_id 和前序关键字段，后续字段按剩余预算剔除。
    kept = {}
    for key, value in payload.items():
        candidate = dict(kept)
        candidate[key] = value
        candidate["_truncated"] = True
        cand_line = prefix + json.dumps(
            candidate, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(cand_line) <= MAX_LINE_CHARS:
            kept = candidate
        else:
            break
    if "trace_id" not in kept and "trace_id" in payload:
        kept = {"trace_id": payload["trace_id"], "_truncated": True}
    text = json.dumps(kept, ensure_ascii=False, separators=(",", ":"), default=str)
    line = prefix + text
    if len(line) > MAX_LINE_CHARS:
        # 极端情况：截断到上限（仍保持单行）。
        line = line[: MAX_LINE_CHARS - 1] + "…"
    return line


def log_event(event, **fields):
    """统一事件日志：输出单行 JSON 到 stdout，自动补 trace_id 与 event。"""
    name = (str(event or "log").strip().replace("\r", " ").replace("\n", " ")) or "log"
    trace_id = str(fields.pop("trace_id", "") or "").strip()
    if not trace_id:
        trace_id = _ensure_trace_value()
    is_error = name == "error" or str(fields.get("level", "")).lower() in ("error", "critical")
    allowed, suppressed = _LIMITER.allow(name, error=is_error)
    if not allowed:
        return None
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "trace_id": trace_id,
        "event": name,
    }
    clean = _sanitize_fields(fields)
    payload.update(clean)
    if suppressed:
        payload["suppressed"] = suppressed
    line = _fit_line("", payload)
    print(line, flush=True)
    return line


class _TraceFilter(logging.Filter):
    def filter(self, record):
        record.trace_id = _ensure_trace_value()
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        trace_id = getattr(record, "trace_id", "") or _ensure_trace_value()
        msg = safe_text(record.getMessage(), MAX_FIELD_CHARS)
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(record.created)),
            "level": record.levelname.lower(),
            "logger": record.name,
            "trace_id": trace_id,
            "msg": msg,
        }
        event = getattr(record, "event", None)
        if event:
            payload["event"] = str(event)
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(_sanitize_fields(extra))
        if record.exc_info:
            payload["error_type"] = error_type(record.exc_info[1])
            payload["error"] = safe_error(record.exc_info[1])
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text) > MAX_LINE_CHARS:
            text = text[: MAX_LINE_CHARS - 1] + "…"
        return text


class _JsonLogHandler(logging.StreamHandler):
    def emit(self, record):
        try:
            key = f"logging:{record.name}:{record.levelno}"
            allowed, _ = _LIMITER.allow(key, error=record.levelno >= logging.ERROR)
            if not allowed:
                return
            msg = self.format(record)
            self.stream.write(msg + self.terminator)
            self.flush()
        except Exception:
            self.handleError(record)


def setup(level=logging.INFO, stream=None):
    """各服务入口统一调用：替换原文本 logging 格式，自动带 trace_id。"""
    env_tid = (os.getenv(TRACE_ENV) or "").strip()
    if env_tid and not TRACE_ID.get():
        TRACE_ID.set(env_tid)
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = _JsonLogHandler(stream or sys.stdout)
    handler.setFormatter(_JsonFormatter())
    handler.addFilter(_TraceFilter())
    root.addHandler(handler)
    root.setLevel(level)
    return handler
