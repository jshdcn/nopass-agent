"""业务观测事件回归：9 类事件按 logx 纯 JSON 输出且不落业务明文标识。"""
import contextlib
import io
import json
import os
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


def run_capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn()
    rows = []
    for line in buf.getvalue().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return result, rows, buf.getvalue()


print("== 编排层 turn/tool 事件 ==")
import orchestrator as O  # noqa: E402

orig_chat = O.chat
orig_probe = O._exec_probe
calls = {"n": 0}


def fake_chat(history, cfg, mock, allow_tools=True):
    calls["n"] += 1
    if calls["n"] == 1:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "probe",
                    "arguments": json.dumps({"command": "cat /etc/hosts | head -1"}),
                },
            }],
        }
    return {"role": "assistant", "content": "done"}


O.chat = fake_chat
O._exec_probe = lambda command, ctx: "ok"
try:
    ctx = {
        "cfg": {"AGENT_TOOLS": "probe"},
        "mock": False,
        "channel": "测试渠道",
        "profile": "p-secret",
        "chat_id": "oc_secret_chat",
        "sender": "ou_secret_sender",
        "trace_id": "abc123abc123",
    }
    actions, rows, raw = run_capture(lambda: O.respond("hello", ctx))
finally:
    O.chat = orig_chat
    O._exec_probe = orig_probe

by_event = {}
for row in rows:
    by_event.setdefault(row.get("event"), []).append(row)
check("respond 产出 turn_start/turn_end/tool_call",
      {"turn_start", "turn_end", "tool_call"} <= set(by_event), sorted(by_event))
start = (by_event.get("turn_start") or [{}])[0]
end = (by_event.get("turn_end") or [{}])[0]
tool = (by_event.get("tool_call") or [{}])[0]
check("turn_start 字段完整",
      start.get("channel") == "测试渠道" and start.get("profile") == "p-secret"
      and start.get("event_kind") == "message" and start.get("confirm_supported") is False,
      start)
check("turn_end 成对并带 rounds/action_count",
      end.get("result") == "ok" and end.get("rounds") == 2
      and end.get("action_count") == len(actions), end)
check("tool_call 记录 probe 形状与指纹",
      tool.get("tool") == "probe" and tool.get("ok") is True
      and tool.get("argv0") == "cat" and tool.get("has_pipe") is True
      and bool(tool.get("argv_fp")), tool)
check("非空业务标识不明文落日志",
      "oc_secret_chat" not in raw and "ou_secret_sender" not in raw
      and "/etc/hosts" not in raw, raw)

print("== 模型 HTTP 事件 ==")
import nopass_agent as A  # noqa: E402

orig_impl = A._call_llm_impl
try:
    A._call_llm_impl = lambda base, key, model, history, cfg, tools=None: (
        True, {"role": "assistant", "content": "ok"}, False)
    _, rows, _ = run_capture(lambda: A._call_llm("http://x", "secret", "m1", [], {}))
    A._call_llm_impl = lambda base, key, model, history, cfg, tools=None: (
        False, "limit exceeded", True)
    _, rows_bad, _ = run_capture(lambda: A._call_llm("http://x", "secret", "m1", [], {}))
finally:
    A._call_llm_impl = orig_impl
check("llm_http 成功状态",
      rows and rows[-1].get("event") == "llm_http"
      and rows[-1].get("model") == "m1" and rows[-1].get("status") == "ok",
      rows)
check("llm_http 限流状态",
      rows_bad and rows_bad[-1].get("status") == "rate_limited"
      and rows_bad[-1].get("error_type") == "RateLimited", rows_bad)

print("== 出站事件 ==")
import deliver as D  # noqa: E402

orig_send = D._send_feishu
try:
    D._send_feishu = lambda chat_id, text, bot_id=None: (True, "")
    _, rows, raw = run_capture(
        lambda: D.deliver("feishu", "oc_secret_chat", "hi", bot_id="cli_secret_bot"))
finally:
    D._send_feishu = orig_send
out = (rows or [{}])[-1]
check("outbound_result 使用指纹且不含明文 ID",
      out.get("event") == "outbound_result" and out.get("ok") is True
      and out.get("chat_id_fp") == logx.fp("oc_secret_chat")
      and out.get("bot_id_fp") == logx.fp("cli_secret_bot")
      and "oc_secret_chat" not in raw and "cli_secret_bot" not in raw, out)

print("== 错误事件 ==")
@O._observed_turn("message", 0)
def _boom(ctx):
    raise RuntimeError("secret-token=abc")

err_ctx = {"channel": "测试渠道", "profile": "p-secret",
           "trace_id": "def456def456"}
try:
    run_capture(lambda: _boom(err_ctx))
except RuntimeError:
    pass
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    try:
        _boom(err_ctx)
    except RuntimeError:
        pass
err_rows = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
check("异常 turn_end 成对且 error 只带脱敏详情",
      any(r.get("event") == "turn_end" and r.get("result") == "error" for r in err_rows)
      and any(r.get("event") == "error" and r.get("stage") == "message"
              and "secret-token=abc" not in json.dumps(r, ensure_ascii=False)
              for r in err_rows), err_rows)

print(f"\n{ok} passed, {len(bad)} failed" + (": " + ", ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
