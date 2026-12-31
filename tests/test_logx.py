"""logx trace/脱敏/线程与队列透传的基础回归。"""
import contextlib
import contextvars
import io
import json
import logging
import os
import queue
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if os.path.isdir(SRC):
    sys.path.insert(0, SRC)

import logx  # noqa: E402

ok = 0
bad = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        bad.append(name)
        print(f"  FAIL  {name}  {detail}")


print("== trace_id 基础 ==")
tid = logx.new_trace_id()
check("trace_id 为 12 位十六进制", bool(re.fullmatch(r"[0-9a-f]{12}", tid)), tid)
check("trace_id 每次随机", tid != logx.new_trace_id())

with contextlib.redirect_stdout(io.StringIO()):
    with logx.trace_scope("aaaaaaaaaaaa"):
        inside = logx.current_trace_id()
        with logx.trace_scope("bbbbbbbbbbbb"):
            nested = logx.current_trace_id()
        after = logx.current_trace_id()
    outside = logx.current_trace_id()
check("trace_scope 绑定并恢复",
      inside == "aaaaaaaaaaaa" and nested == "bbbbbbbbbbbb"
      and after == "aaaaaaaaaaaa", (inside, nested, after))
check("trace_scope 退出恢复原上下文", outside == "", outside)

env_headers = {"x-trace-id": "0123456789ab"}
h_token = logx.bind_headers(env_headers)
check("bind_headers 大小写不敏感",
      logx.current_trace_id() == "0123456789ab", logx.current_trace_id())
logx.reset_trace(h_token)
check("bind_headers 返回 token 可恢复上下文",
      logx.current_trace_id() == "", logx.current_trace_id())
check("trace_id_from_headers 只读不生成",
      logx.trace_id_from_headers({"X-Trace-Id": "abcdabcdabcd"}) == "abcdabcdabcd"
      and logx.trace_id_from_headers({}) == "")
with logx.trace_scope("0123456789ab"):
    check("header 产出 X-Trace-Id",
          logx.header().get(logx.TRACE_HEADER) == "0123456789ab", logx.header())


def header_fallback_worker():
    h = logx.header().get(logx.TRACE_HEADER)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        logx.log_event("header_fallback_event", message="x")
    return h, json.loads(buf.getvalue().strip()).get("trace_id")


h_tid, log_tid = contextvars.Context().run(header_fallback_worker)
check("无上下文时 header 与本地日志使用同一 fallback trace_id",
      h_tid == log_tid and bool(re.fullmatch(r"[0-9a-f]{12}", h_tid or "")),
      (h_tid, log_tid))

seen = []


def worker():
    seen.append((logx.current_trace_id(),
                 logx.log_event("worker_event", message="worker")))


with contextlib.redirect_stdout(io.StringIO()):
    with logx.trace_scope("111122223333"):
        t = logx.spawn(worker)
        t.start()
        t.join()
check("spawn 子线程继承 trace_id", seen and seen[0][0] == "111122223333",
      seen[0][0] if seen else "none")

q = queue.Queue()
with contextlib.redirect_stdout(io.StringIO()):
    with logx.trace_scope("444455556666"):
        task = logx.enqueue(q, {"kind": "message"})
got = q.get_nowait()
check("enqueue 队列任务显式带 trace_id",
      task.get("trace_id") == "444455556666"
      and got.get("trace_id") == "444455556666", got)

print("== 单行 JSON、旧日志接管与脱敏 ==")
out = io.StringIO()
with contextlib.redirect_stdout(out):
    with logx.trace_scope("777788889999"):
        logx.log_event("legacy_legacy_message", level="info",
                       message="[模块] 旧日志\n第二行", detail="key=SECRET")
        logx.log_event("legacy_secret_event", channel="wecom",
                       access_token="secret-token",
                       response_url="https://x.invalid/p?key=SECRET",
                       error="https://x.invalid/p?token=SECRET",
                       detail="key=SECRET token=abc")
lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
check("log_event 单行输出", len(lines) == 2, lines)
line = lines[0]
payload = json.loads(line)
check("纯 JSON 单行输出、事件名和 trace_id 正确",
      payload.get("event") == "legacy_legacy_message"
      and payload.get("trace_id") == "777788889999", line)
check("旧日志 message 保留原文与换行",
      payload.get("message") == "[模块] 旧日志\n第二行", payload)
secret_line = lines[1]
secret_payload = json.loads(secret_line)
check("凭据和 URL 字段自动落指纹且不落原文",
      all(k not in secret_payload for k in ("access_token", "response_url"))
      and secret_payload.get("access_token_fp") == logx.fp("secret-token")
      and secret_payload.get("response_url_fp")
      == logx.fp("https://x.invalid/p?key=SECRET"),
      secret_payload)
check("日志文本里不出现明文 URL query/token/原文",
      "SECRET" not in secret_line and "https://x.invalid" not in secret_line
      and "secret-token" not in secret_line,
      secret_line)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    with logx.trace_scope("777788889999"):
        logx.log_event("business_fields_event", chat_id="chat-123",
                       sender="user-456", bot_id="bot-1")
biz_payload = json.loads(out.getvalue().strip())
check("业务标识字段不被公共模块强制改写",
      biz_payload.get("chat_id") == "chat-123"
      and biz_payload.get("sender") == "user-456"
      and biz_payload.get("bot_id") == "bot-1", biz_payload)
check("提供 fp() 供业务字段主动脱敏",
      len(logx.fp("chat-123")) == 8, logx.fp("chat-123"))
check("safe_error 带异常类型并脱敏",
      logx.safe_error(ValueError("GET https://x.invalid/p?key=SECRET failed"))
      .startswith("ValueError: ")
      and "SECRET" not in logx.safe_error(ValueError("?key=SECRET")),
      logx.safe_error(ValueError("?key=SECRET")))

out = io.StringIO()
with contextlib.redirect_stdout(out):
    with logx.trace_scope("aaaaaaaaaaaa"):
        logx.log_event("long_event", message="x" * 2000, detail="y" * 2000)
line = out.getvalue().strip()
payload = json.loads(line)
check("单字段截断到 256 字以内且整行不超过 4096",
      len(payload.get("detail", "")) <= 256
      and len(payload.get("message", "")) <= 256 and len(line) <= 4096,
      (len(payload.get("detail", "")), len(payload.get("message", "")), len(line)))

print("== 限流 ==")
out = io.StringIO()
with contextlib.redirect_stdout(out):
    with logx.trace_scope("aaaaaaaaaaaa"):
        for i in range(305):
            logx.log_event("burst_event", message=str(i))
burst = out.getvalue().splitlines()
check("同一事件 300 条/分钟上限", len(burst) == 300, len(burst))
out = io.StringIO()
with contextlib.redirect_stdout(out):
    with logx.trace_scope("aaaaaaaaaaaa"):
        for i in range(305):
            logx.log_event("burst_error", level="error", message=str(i))
check("ERROR 事件不限流", len(out.getvalue().splitlines()) == 305,
      len(out.getvalue().splitlines()))

print("== 标准 logging 自动带 trace_id ==")
stream = io.StringIO()
handler = logx.setup(stream=stream, level=logging.INFO)
try:
    with logx.trace_scope("ccccdddddddd"):
        logging.getLogger("nopass.test").info("hello log")
finally:
    root = logging.getLogger()
    root.removeHandler(handler)
rows = [json.loads(ln) for ln in stream.getvalue().splitlines() if ln.strip()]
check("logging 输出单行 JSON 且带 trace_id",
      rows and rows[-1].get("trace_id") == "ccccdddddddd"
      and rows[-1].get("msg") == "hello log", rows)

print(f"\n{ok} passed, {len(bad)} failed" + (": " + ", ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
