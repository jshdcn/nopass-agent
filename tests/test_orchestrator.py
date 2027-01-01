import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import types
from urllib.error import HTTPError as _HTTPError
import hashlib as _H

HERE = os.path.dirname(os.path.abspath(__file__))
# 实装后自有代码在 /opt/nopass-agent；CI 先 dpkg -i 再跑测试，优先从安装布局导入，
# 本地未安装时回退到仓库 src/。
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

# 测试不依赖部署环境：config 只在服务端存在，这里给个空实现
if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    _stub.load_profile_config = lambda *_a, **_k: {}
    _stub.profile_allows_shell = lambda cfg: str(
        (cfg or {}).get("AGENT_ALLOW_SHELL") or "").strip().lower() in (
            "1", "true", "yes", "on")
    sys.modules["config"] = _stub

import orchestrator as O
import nopass_agent as PA

# 本机没有部署目录，把执行层的 cwd 指到可写位置
PA.SYS_CWD = "/tmp"

STATE = {"out": "好的"}
O.chat = lambda messages, cfg, mock, allow_tools=True: STATE["out"]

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


def reset():
    importlib.invalidate_caches()
    O._STORE = None
    O._EXT = False
    O._PENDING.clear()
    for k in ("NOPASS_STORE", "NOPASS_EXTENSION"):
        os.environ.pop(k, None)


def ctx(**kw):
    base = {
        "cfg": {"AGENT_TOOLS": "probe,propose"}, "mock": True,
        "channel": "飞书", "chat_id": "oc_1",
        "sender": "u1", "allow_shell": True,
    }
    base.update(kw)
    return base


def tool_msg(name, call_id="c1", **args):
    """构造 OpenAI 原生 tool_calls 的 assistant 消息。"""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
    }


print("== 命令 ==")
reset()
r = O.respond("/sys echo pa-test", ctx())
check("命令执行为文本动作", len(r) == 1 and r[0]["type"] == "text" and "pa-test" in r[0]["text"], r)
check("命令不写会话历史", O.store().history("飞书:oc_1") == [])

print("== 闲聊 ==")
reset()
STATE["out"] = "好的"
O.respond("你好", ctx())
O.respond("再说一句", ctx())
h = O.store().history("飞书:oc_1")
check("两轮累积四條", len(h) == 4, len(h))
check("首条是 user", h[0]["role"] == "user")
check("system prompt 不进存储", all(m["role"] != "system" for m in h))

print("== 确认：渠道不支持 ==")
reset()
STATE["out"] = tool_msg("propose", command="rm -rf /tmp/pa-noop")
r = O.respond("帮我清一下", ctx(confirm_supported=False))
check("不支持确认时回普通文本", len(r) == 1 and r[0]["type"] == "text", r)
check("不附命令注解", "rm -rf" not in r[0]["text"], r)
check("不支持时不登记 pending", len(O._PENDING) == 0)
check("不支持时 tool_calls 有回执", any(
    m.get("role") == "tool" and m.get("tool_call_id") == "c1" for m in O.store().history("飞书:oc_1")),
    O.store().history("飞书:oc_1"))

print("== 确认：渠道支持 ==")
reset()
STATE["out"] = tool_msg("propose", command="rm -rf /tmp/pa-noop")
r = O.respond("帮我清一下", ctx(confirm_supported=True))
check("返回 confirm 动作", len(r) == 1 and r[0]["type"] == "confirm", r)
check("pending 已登记", r and r[0]["id"] in O._PENDING)
check("动作字段完整", r and set(r[0]) == {"type", "id", "text", "yes", "no"}, r)
check("卡片展示带前缀命令", r and r[0]["text"] == "/sys rm -rf /tmp/pa-noop", r)
check("确认卡片也有 tool 回执", any(
    m.get("role") == "tool" and m.get("tool_call_id") == "c1" for m in O.store().history("飞书:oc_1")),
    O.store().history("飞书:oc_1"))
pid = r[0]["id"]

r2 = O.on_choice(ctx(chat_id="oc_2"), pid)
check("跨会话点击被丢弃", r2 == [])
check("pending 一次性消费", pid not in O._PENDING)

print("== 确认：接受执行 ==")
reset()
STATE["out"] = tool_msg("propose", command="echo confirm-ok")
r = O.respond("x", ctx(confirm_supported=True))
res = O.on_choice(ctx(), r[0]["id"])
check("接受后真正执行", len(res) == 1 and "confirm-ok" in res[0]["text"], res)

print("== 确认：拒绝 ==")
reset()
STATE["out"] = tool_msg("propose", command="echo nope")
r = O.respond("x", ctx(confirm_supported=True))
hist_before = len(O.store().history("飞书:oc_1"))
res = O.on_choice(ctx(), r[0]["id"], accept=False)
check("拒绝什么都不做", res == [])
check("拒绝也清掉 pending", len(O._PENDING) == 0)
hist_after = len(O.store().history("飞书:oc_1"))
check("拒绝不追加历史", hist_after == hist_before, (hist_before, hist_after))

print("== 心跳 ==")
reset()
beats = []
old_hb = O.HEARTBEAT_SEC
O.HEARTBEAT_SEC = 0.2
try:
    O.respond("/sys sleep 1.2", ctx(notify=beats.append))
finally:
    O.HEARTBEAT_SEC = old_hb
check("长命令有进度回报", len(beats) >= 2, beats)
check("进度文案不含命令内容", all("sleep" not in b for b in beats), beats)

reset()
r = O.respond("/sys echo no-notify", ctx())
check("无 notify 也正常执行", "no-notify" in r[0]["text"], r)

print("== 扩展 ==")
extdir = tempfile.mkdtemp()
with open(os.path.join(extdir, "nopass_ext_demo.py"), "w") as fh:
    fh.write(
        "def handle(content, ctx):\n"
        "    if content.startswith('拦截'):\n"
        "        return [{'type': 'text', 'text': 'EXT:' + content}]\n"
        "    return None\n"
        "def context(key, ctx):\n"
        "    return 'RAG标记'\n"
    )
sys.path.insert(0, extdir)
reset()
os.environ["NOPASS_EXTENSION"] = "nopass_ext_demo"
r = O.respond("拦截我", ctx())
check("扩展可拦截消息", bool(r) and r[0]["text"].startswith("EXT:"), r)

captured = {}


def cap_chat(messages, cfg, mock, allow_tools=True):
    captured["system"] = messages[0]["content"]
    return "ok"


O.chat = cap_chat
reset()
os.environ["NOPASS_EXTENSION"] = "nopass_ext_demo"
O.respond("普通聊天", ctx())
check("扩展可注入上下文", "RAG标记" in captured.get("system", ""), captured.get("system", "")[:80])
check("system 固定说明总轮次", "最多6轮" in captured.get("system", "") and "前5轮可调用工具" in captured.get("system", ""), captured.get("system", ""))
old_max = O.MAX_TOOL_ROUNDS
O.MAX_TOOL_ROUNDS = 7
try:
    prompt7 = O._system_prompt("飞书:oc_1", ctx())
finally:
    O.MAX_TOOL_ROUNDS = old_max
check("轮次说明跟随 MAX_TOOL_ROUNDS", "最多7轮" in prompt7 and "前6轮可调用工具" in prompt7, prompt7)
no_tool_prompt = O._system_prompt("飞书:oc_1", ctx(cfg={"AGENT_PLUGINS": "none"}))
check("无工具 profile 不提示工具轮次", "最多6轮" not in no_tool_prompt, no_tool_prompt)

reset()
os.environ["NOPASS_EXTENSION"] = "no_such_module_xyz"
O.chat = lambda messages, cfg, mock, allow_tools=True: "ok"
r = O.respond("普通聊天", ctx())
check("扩展加载失败不影响本体", bool(r) and r[0]["type"] == "text")
check("失败后按无扩展处理", O.extension() is None)

print("== 存储 ==")
reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: "ok"
O.respond("hi", ctx())
O.respond("hi", ctx())

s = O.MemoryStore()
s.append("k", "user", "a")
snap = s.history("k")
snap.append({"role": "user", "content": "注入"})
check("history 返回副本", len(s.history("k")) == 1)

with open(os.path.join(extdir, "bad_store.py"), "w") as fh:
    fh.write("def open_store():\n    return object()\n")
reset()
os.environ["NOPASS_STORE"] = "bad_store"
check("坏存储回退内存", O.store().name == "memory")

with open(os.path.join(extdir, "good_store.py"), "w") as fh:
    fh.write(
        "class S:\n"
        "    name = 'sqlite-stub'\n"
        "    def __init__(self): self.d = {}\n"
        "    def append(self, k, role, content, extra=None):\n"
        "        m = {'role': role, 'content': content}\n"
        "        if extra: m.update(extra)\n"
        "        self.d.setdefault(k, []).append(m)\n"
        "    def history(self, k):\n"
        "        return list(self.d.get(k, []))\n"
        "def open_store():\n"
        "    return S()\n"
    )
reset()
os.environ["NOPASS_STORE"] = "good_store"
check("外部存储可挂载", O.store().name == "sqlite-stub")

# ---- reply 引用：编排层只消费接入层归一化好的 reply_text ----
print("== 引用 ==")
captured = {}


def cap_chat(messages, cfg, mock, allow_tools=True):
    captured["last_user"] = messages[-1]["content"]
    return "收到"


reset()
O.chat = cap_chat
O.respond("引用报文内嵌正文", ctx(reply_text="上一条是报表没跑出来"))
check("内嵌引用正文拼入旁白", "报表没跑出来" in captured["last_user"], captured["last_user"])
check("引用块带旁白前缀", captured["last_user"].startswith("【引用消息】"), captured["last_user"])
check("本轮原话保留", "引用报文内嵌正文" in captured["last_user"], captured["last_user"])

reset()
O.respond("没有引用的普通聊天", ctx())
check("无 reply_text 时原文不动", captured["last_user"] == "没有引用的普通聊天", captured["last_user"])

# 外部后端不提供索引方法也不影响：编排层不再调用 remember/recall
reset()
os.environ["NOPASS_STORE"] = "good_store"
O.respond("普通聊天", ctx())
check("无索引后端正常响应", bool(O.store().history("飞书:oc_1")))
os.environ.pop("NOPASS_STORE")

# 确认接受：命令与结果回写历史，角色为 user/assistant 旁白
reset()
STATE["out"] = tool_msg("propose", command="echo step-one")
chat_calls = {"n": 0}


def count_chat(m, cfg, mock, allow_tools=True):
    chat_calls["n"] += 1
    return STATE["out"]


O.chat = count_chat
r = O.respond("分步做一下", ctx(confirm_supported=True))
calls_before = chat_calls["n"]
res = O.on_choice(ctx(confirm_supported=True), r[0]["id"])
hist = O.store().history("飞书:oc_1")
check("命令以 user 旁白入历史", any(x["role"] == "user" and "【已执行命令】/sys echo step-one" in x["content"] for x in hist), hist)
check("结果以 assistant 旁白入历史", any(
    x["role"] == "assistant" and "【命令执行结果】" in (x.get("content") or "")
    and "step-one" in (x.get("content") or "") for x in hist), hist)
check("当条只回显结果", len(res) == 1 and "step-one" in res[0]["text"], res)
check("确认当下不额外调模型", chat_calls["n"] == calls_before, chat_calls)

# 历史回写异常不阻断命令结果：模拟后端 append 抛错
reset()
STATE["out"] = tool_msg("propose", command="echo boom")
boom = O.store()
boom.append = lambda *a: (_ for _ in ()).throw(RuntimeError("后端抖动"))
r = O.respond("x", ctx(confirm_supported=True))
res = O.on_choice(ctx(confirm_supported=True), r[0]["id"])
check("回写失败仍回显命令结果", len(res) == 1 and "boom" in res[0]["text"], res)

print("== 原生 Function calling：probe 工具 ==")
sandbox_calls = []
pushed = []
undelivered = []
real_record = O._record_undelivered
O._record_undelivered = lambda ctx, text: undelivered.append(text)


def fake_sandbox(argv, ctx):
    sandbox_calls.append(argv)
    return "[sandbox] " + " ".join(argv)


O._sandbox_shell = fake_sandbox

# 模型回吐 probe tool_calls → 隔离执行 → 结果以 role="tool" 回喂模型并落 history → 最终答复吐 IM
reset()
sandbox_calls.clear()
seen_messages = []


def tool_loop(messages, cfg, mock, allow_tools=True):
    seen_messages.append(list(messages))
    if len(seen_messages) == 1:
        return tool_msg("probe", command="ps aux")
    return "进程看起来正常"


O.chat = tool_loop
r = O.respond("看下进程", ctx(notify=pushed.append))
check("probe 走隔离单元，收到 argv", sandbox_calls == [["sh", "-c", "ps aux"]], sandbox_calls)
check("最终答复吐给 IM", len(r) == 1 and r[0]["type"] == "text" and "进程看起来正常" in r[0]["text"], r)
check("不推原始输出到 IM", pushed == [], pushed)
check("不进 undelivered.jsonl", undelivered == [], undelivered)
check("第二轮把 tool 结果回喂模型", len(seen_messages) == 2 and any(
    m.get("role") == "tool" and "[sandbox] sh -c ps aux" in (m.get("content") or "")
    for m in seen_messages[1]), seen_messages)
hist = O.store().history("飞书:oc_1")
check("tool 结果以 role=tool 落 history", any(
    m["role"] == "tool" and "[sandbox] sh -c ps aux" in (m.get("content") or "") for m in hist), hist)
check("assistant tool_calls 也落 history", any(
    m["role"] == "assistant" and m.get("tool_calls") for m in hist), hist)

# 外部存储后端也能完整落 tool_calls / role="tool" 消息
reset()
os.environ["NOPASS_STORE"] = "good_store"
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()
rounds = {"n": 0}


def ext_store_loop(messages, cfg, mock, allow_tools=True):
    rounds["n"] += 1
    return tool_msg("probe", call_id="c_ext", command="free -m") if rounds["n"] == 1 else "内存还行"


O.chat = ext_store_loop
r = O.respond("查下内存", ctx())
hist = O.store().history("飞书:oc_1")
check("外部存储保留 tool 结果与 call_id", any(
    m.get("role") == "tool" and m.get("tool_call_id") == "c_ext"
    and "[sandbox] sh -c free -m" in (m.get("content") or "") for m in hist), hist)
check("外部存储保留 assistant tool_calls", any(
    m.get("role") == "assistant" and m.get("tool_calls") for m in hist), hist)
os.environ.pop("NOPASS_STORE")

# 不设命令白名单、不套 /sys 授权：任意命令都直交隔离单元
reset()
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()
loop = {"n": 0}


def once_probe(messages, cfg, mock, allow_tools=True):
    loop["n"] += 1
    return tool_msg("probe", command="curl -s http://169.254.169.254/") if loop["n"] == 1 else "好的"


O.chat = once_probe
r = O.respond("试试", ctx(sender="stranger", allow_shell=False))
check("probe 不设命令白名单", sandbox_calls == [["sh", "-c", "curl -s http://169.254.169.254/"]], sandbox_calls)
check("不要求 allow_shell 与 sender 白名单", len(r) == 1 and r[0]["text"] == "好的", (sandbox_calls, r))

# 人发 IM 的 /probe 文本不再被解析为命令
reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: "好的"
before = len(sandbox_calls)
r = O.respond("/probe ps aux", ctx())
check("IM 入口不解析 /probe", len(r) == 1 and r[0]["type"] == "text" and "好的" in r[0]["text"], r)
check("IM 发 /probe 不调隔离单元", len(sandbox_calls) == before, sandbox_calls)

# 工具轮次上限与未知工具
reset()
O._sandbox_shell = fake_sandbox
O.chat = lambda messages, cfg, mock, allow_tools=True: tool_msg("probe", command="free -m")
r = O.respond("一直查", ctx())
check("工具轮次达上限后收尾", len(r) == 1 and "轮次已达上限" in r[0]["text"], r)

reset()
O._sandbox_shell = fake_sandbox
loop2 = {"n": 0}


def once_unknown(messages, cfg, mock, allow_tools=True):
    loop2["n"] += 1
    return tool_msg("unknown_tool", command="x") if loop2["n"] == 1 else "已收到"


O.chat = once_unknown
r = O.respond("未知", ctx())
hist = O.store().history("飞书:oc_1")
check("未知工具回 tool 错误", any(
    m.get("role") == "tool" and "未知工具" in (m.get("content") or "") for m in hist), hist)
check("未知工具后仍给最终答复", len(r) == 1 and r[0]["text"] == "已收到", r)

O._record_undelivered = real_record

# launch 拼装 + 读端截断：mock Popen/run，校验属性、argv 直交与 OOM 防护（不碰真实 systemd）
captured = {}
real_popen = PA.subprocess.Popen
real_run = PA.subprocess.run
real_getpgid = PA.os.getpgid


def _no_such_pgid(pid):
    raise ProcessLookupError(pid)


class _FakePipe:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, n):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        pass


class _FakePopen:
    def __init__(self, launch, **kw):
        captured["launch"] = launch
        captured["kw"] = kw
        # 用真实存在的 pgid 会误杀宿主机进程组，测试里固定报查不到该组
        self.pid = 12345
        self.returncode = 0
        self.stdout = _FakePipe(captured.get("chunks", [b"ps-ok\n"]))

    def wait(self, timeout=None):
        if captured.get("timeout_once"):
            captured["timeout_once"] = False
            raise subprocess.TimeoutExpired(captured["launch"], timeout)
        return self.returncode

    def kill(self):
        self.returncode = -9


def _fake_run(cmd, **kw):
    captured.setdefault("kills", []).append(cmd)
    class R:
        pass
    return R()


PA.subprocess.Popen = _FakePopen
PA.subprocess.run = _fake_run
PA.os.getpgid = _no_such_pgid
try:
    out = PA._sandbox_shell(["ps", "aux"], ctx(channel="飞书", chat_id="oc_1"))
    # 大输出：远超 16KB 读端上限，应在读满后停读并收单元
    captured["chunks"] = [b"x" * 4096] * 20
    captured["kills"] = []
    big_out = PA._sandbox_shell(["yes"], ctx())
    big_kills = list(captured["kills"])
    # 超时分支：外层 wait 超时后应 killpg + systemctl kill
    captured["chunks"] = [b"hang\n"]
    captured["kills"] = []
    captured["timeout_once"] = True
    timeout_out = PA._sandbox_shell(["sleep", "999"], ctx())
finally:
    PA.subprocess.Popen = real_popen
    PA.subprocess.run = real_run
    PA.os.getpgid = real_getpgid
launch = captured["launch"]
props = [launch[i + 1] for i, v in enumerate(launch) if v == "-p"]
check("launch 首段为 sudo systemd-run", launch[0] == "sudo" and launch[1] == "systemd-run", launch)
check("账号隔离属性齐全", all(p in props for p in (
    "DynamicUser=yes", "PrivateTmp=yes", "PrivateIPC=yes", "NoNewPrivileges=yes",
    "ProtectSystem=strict", "ProtectHome=yes", "PrivateDevices=yes")), props)
check("网络隔离生效", "PrivateNetwork=yes" in props, props)
check("敏感配置与状态目录不可访问", all(f"InaccessiblePaths=-{p}" in props for p in PA.INACCESSIBLE_PATHS), props)
check("配置与状态目录被封", PA.INACCESSIBLE_PATHS == ("/etc/nopass-agent", "/var/lib/nopass-agent"), PA.INACCESSIBLE_PATHS)
check("插件与源码目录只读可见", all("/opt/nopass-agent" not in p for p in props if p.startswith("InaccessiblePaths=")), props)
check("带 RuntimeMaxSec", "RuntimeMaxSec=60" in props, props)
check("无读写豁免路径", not any(p.startswith(("ReadWritePaths=", "StateDirectory=")) for p in props), props)
check("工作目录挪到 /tmp", launch[launch.index("--working-directory") + 1] == "/tmp", launch)
check("走 argv 不经 sh -c", "/bin/sh" not in launch and "-c" not in launch, launch)
check("注入会话环境", "--setenv" in launch and any("NOPASS_CHANNEL=feishu" in e for e in launch), launch)
check("argv 落在 -- 之后", launch[launch.index("--") + 1:] == ["sleep", "999"], launch)
check("返回 stdout 文本", "ps-ok" in out, out)
check("start_new_session 开启", captured["kw"].get("start_new_session") is True, captured["kw"])
check("读端截断不 OOM", "字节上限，已终止单元" in big_out and len(big_out) <= PA.SANDBOX_MAX_OUTPUT + 120, big_out)
check("读端截断后收单元", any("systemctl" in c and "kill" in c for c in big_kills), big_kills)
check("超时分支收单元", "受控探测超时" in timeout_out and any("systemctl" in c for c in captured["kills"]), timeout_out)

# _call_llm：带 tools 声明并解析 tool_calls
captured_post = {}
real_post = PA.requests.post


class _Resp:
    status_code = 200

    def json(self):
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c9", "type": "function",
                            "function": {"name": "probe",
                                         "arguments": '{"command": "free -m"}'}}],
        }}]}


def fake_post(url, headers=None, json=None, timeout=None):
    captured_post["json"] = json
    return _Resp()


PA.requests.post = fake_post
try:
    llm_ok, message, limited = PA._call_llm("http://x", "k", "m", [], {}, tools=PA.TOOLS)
finally:
    PA.requests.post = real_post
check("请求带 tools 声明", captured_post["json"].get("tools") == PA.TOOLS, captured_post["json"])
check("解析 tool_calls", llm_ok and message.get("tool_calls")[0]["function"]["name"] == "probe", message)
check("tool 表含 probe、propose 与 memory",
      [t["function"]["name"] for t in PA.TOOLS] == ["probe", "propose", "memory"],
      PA.TOOLS)

# 并行 tool_calls：只执行首个，其余补 tool 回执
reset()
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()


def two_calls(messages, cfg, mock, allow_tools=True):
    return {
        "role": "assistant", "content": None,
        "tool_calls": [
            {"id": "p1", "type": "function",
             "function": {"name": "probe", "arguments": '{"command": "free -m"}'}},
            {"id": "p2", "type": "function",
             "function": {"name": "probe", "arguments": '{"command": "df -h"}'}},
        ],
    }


call_rounds = {"n": 0}


def two_calls_once(messages, cfg, mock, allow_tools=True):
    call_rounds["n"] += 1
    return two_calls(messages, cfg, mock, allow_tools) if call_rounds["n"] == 1 else "好了"


O.chat = two_calls_once
r = O.respond("一起查", ctx())
hist = O.store().history("飞书:oc_1")
check("并行调用只执行首个", sandbox_calls == [["sh", "-c", "free -m"]], sandbox_calls)
check("并行调用其余补全 tool 回执", any(
    m.get("role") == "tool" and m.get("tool_call_id") == "p2"
    and "不支持并行" in (m.get("content") or "") for m in hist), hist)
check("并行兜底后仍有最终答复", len(r) == 1 and r[0]["text"] == "好了", r)

# propose 在首位、其后还有 probe：返回卡片前同样要给剩余 call 补回执
reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: STATE["out"]
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()
STATE["out"] = {
    "role": "assistant", "content": None,
    "tool_calls": [
        {"id": "p1", "type": "function",
         "function": {"name": "propose", "arguments": '{"command": "df -h"}'}},
        {"id": "p2", "type": "function",
         "function": {"name": "probe", "arguments": '{"command": "free -m"}'}},
    ],
}
r = O.respond("x", ctx(confirm_supported=True))
hist = O.store().history("飞书:oc_1")
check("propose 首位仍返回确认卡片", len(r) == 1 and r[0]["type"] == "confirm", r)
check("propose 首位时剩余 call 补全回执", any(
    m.get("role") == "tool" and m.get("tool_call_id") == "p2"
    and "不支持并行" in (m.get("content") or "") for m in hist), hist)
check("propose 首位时 probe 不被静默执行", sandbox_calls == [], sandbox_calls)

# 最后一轮关闭 tools，保证模型产摘要
reset()
O._sandbox_shell = fake_sandbox
seen_tools = []


def round_probe(messages, cfg, mock, allow_tools=True):
    seen_tools.append(allow_tools)
    return tool_msg("probe", command="free -m")


O.chat = round_probe
r = O.respond("一直查", ctx())
check("最后一轮不带 tools", seen_tools == [True, True, True, True, True, False], seen_tools)
check("收尾文案入 history", any(
    m.get("role") == "assistant" and "轮次已达上限" in (m.get("content") or "")
    for m in O.store().history("飞书:oc_1")), O.store().history("飞书:oc_1"))

# push 复用工具回环：不写 history，仍注入主渠道 chat_id
reset()
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()
push_ctxs = []
push_rounds = {"n": 0}


def fake_sandbox_with_ctx(argv, c):
    push_ctxs.append(c.get("chat_id"))
    sandbox_calls.append(argv)
    return "[sandbox] " + " ".join(argv)


O._sandbox_shell = fake_sandbox_with_ctx


def push_loop(messages, cfg, mock, allow_tools=True):
    push_rounds["n"] += 1
    return tool_msg("probe", command="free -m") if push_rounds["n"] == 1 else "内存充足"


O.chat = push_loop
real_home = O._load_home
O._load_home = lambda: {"name": "飞书", "chat_id": "oc_1"}
try:
    r = O.push("查一下内存", {"AGENT_TOOLS": "probe,propose"})
finally:
    O._load_home = real_home
check("push 走工具回环不静默丢", len(r) == 1 and r[0]["text"] == "内存充足", r)
check("push 不写会话历史", O.store().history("定时任务:oc_1") == [], O.store().history("定时任务:oc_1"))
check("push 注入主渠道 chat_id", push_ctxs == ["oc_1"], push_ctxs)

# propose：接管三个运维动作与空命令
reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: tool_msg("propose", command="status")
r = O.respond("看下状态", ctx(confirm_supported=True))
check("propose 登记 /status", r[0]["type"] == "confirm" and r[0]["text"] == "/status"
      and O._PENDING[r[0]["id"]][0] == "/status", r)
check("propose 规范化", O._normalize_propose("status") == "/status"
      and O._normalize_propose("/status") == "/status"
      and O._normalize_propose("/sys df -h") == "/sys df -h"
      and O._normalize_propose("df -h") == "/sys df -h"
      and O._normalize_propose("/update") == "/update"
      and O._normalize_propose("/status 5") == "/status"
      and O._normalize_propose("/sys") == "")

reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: tool_msg("propose", command="df -h")
r = O.respond("查磁盘", ctx(confirm_supported=True))
check("propose 给 shell 命令补 /sys 前缀", r[0]["text"] == "/sys df -h"
      and O._PENDING[r[0]["id"]][0] == "/sys df -h", r)

reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: tool_msg("propose", command="  ")
r = O.respond("空的", ctx(confirm_supported=True))
check("propose 空命令不渲染卡片", len(r) == 1 and r[0]["type"] == "text" and len(O._PENDING) == 0, r)
check("propose 空命令回 tool 错误", any(
    m.get("role") == "tool" and "空命令" in (m.get("content") or "")
    for m in O.store().history("飞书:oc_1")), O.store().history("飞书:oc_1"))

# 严格 sender 比对：任一侧为空即丢弃
reset()
STATE["out"] = tool_msg("propose", command="echo strict")
O.chat = lambda messages, cfg, mock, allow_tools=True: STATE["out"]
r = O.respond("x", ctx(confirm_supported=True))
check("缺失 sender 的回传被丢弃", O.on_choice(ctx(sender=""), r[0]["id"]) == [])

# 全局历史清理：中段悬空 tool_calls 与孤儿 tool 一并丢，字段瘦身
dirty = [
    {"role": "user", "content": "a", "extra": 1},
    {"role": "assistant", "content": None,
     "tool_calls": [{"id": "x1", "function": {"name": "probe", "arguments": "{}"}}],
     "refusal": "junk"},
    {"role": "user", "content": "b"},
    {"role": "tool", "tool_call_id": "x2", "content": "orphan"},
    {"role": "assistant", "content": None,
     "tool_calls": [{"id": "x3", "function": {"name": "probe", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "x3", "content": "ok"},
]
clean = O._clean_history(dirty)
check("全局清理悬空 tool_calls 与孤儿 tool", [m.get("role") for m in clean] ==
      ["user", "user", "assistant", "tool"], clean)
check("回灌只留标准字段", all(set(m) <= {"role", "content", "tool_calls", "tool_call_id"} for m in clean), clean)

# 请求体带 parallel_tool_calls:false
captured_post = {}
real_post = PA.requests.post


class _Resp2:
    status_code = 200

    def json(self):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


def fake_post2(url, headers=None, json=None, timeout=None):
    captured_post["json"] = json
    return _Resp2()


PA.requests.post = fake_post2
try:
    PA._call_llm("http://x", "k", "m", [], {}, tools=PA.TOOLS)
finally:
    PA.requests.post = real_post
check("请求体关闭并行工具调用", captured_post["json"].get("parallel_tool_calls") is False, captured_post["json"])

# pending 过期回收：时间戳在元组第 2 位，过期后被清掉
reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: STATE["out"]
STATE["out"] = tool_msg("propose", command="echo ttl")
r = O.respond("x", ctx(confirm_supported=True))
pid = r[0]["id"]
with O._PENDING_LOCK:
    item = O._PENDING[pid]
    O._PENDING[pid] = (item[0], time.time() - 9999) + item[2:]
O._prune_pending()
check("过期 pending 被回收", pid not in O._PENDING, list(O._PENDING))

# ---------------------------------------------------------------- /update 只拉 Release 包
print()
print("== /update 从 Release 取包")


class _FakeRun:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


_real_run, _real_http, _real_release = O._run_cmd, O._http_get_bytes, O._release_json
_real_debout = O.DEB_OUT
_real_updatedir = O.UPDATE_DIR
# /var/lib/nopass-agent 属 root，测试把落盘目录指到临时目录
_DEBTMP = tempfile.mkdtemp(prefix="nopass-update-")
_VER = "0.1.0-1"


def _names(ver=_VER):
    return [f"{p}_{ver}_all.deb" for p in O.DEB_PKGS] + [O.RELEASE_SUMS]


def _blob(name):
    return ("deb-bytes:" + name).encode()


def _sums_blob(names, bad=None):
    lines = []
    for n in names:
        if not n.endswith(".deb"):
            continue
        d = (bad or {}).get(n) or _H.sha256(_blob(n)).hexdigest()
        lines.append(f"{d}  {n}")
    return ("\n".join(lines) + "\n").encode()


def _release(names):
    return {
        "tag_name": "v0.1.0",
        "published_at": "2026-12-23T02:20:00Z",
        "assets": [
            {"name": n, "browser_download_url": "https://example.invalid/" + n}
            for n in names
        ],
    }


def _patch(release, bad=None, installed_plugins=None, host_arch="amd64",
           installed_pkgs=None):
    calls = {"run": [], "urls": []}

    def fake_http(url, token="", accept="application/octet-stream", timeout=120):
        calls["urls"].append(url)
        name = url.rsplit("/", 1)[-1]
        if name == O.RELEASE_SUMS:
            return _sums_blob([a["name"] for a in release["assets"]], bad)
        return _blob(name)

    def fake_run(cmd, timeout=None):
        calls["run"].append(cmd)
        if cmd.startswith("dpkg-query"):
            if "nopass-agent-plugin-*" in cmd:
                pkgs = (dict(installed_pkgs) if installed_pkgs is not None
                        else {p: _VER for p in O.DEB_PKGS})
                pkgs.update(installed_plugins or {})
                text = "".join(
                    f"{pkg}\t{ver}\tinstall ok installed\n"
                    for pkg, ver in pkgs.items()
                )
                return _FakeRun(0, text)
            return _FakeRun(0, _VER + "\n")
        if cmd.startswith("dpkg --print-architecture"):
            return _FakeRun(0, host_arch + "\n")
        return _FakeRun(0, "", "")

    O.DEB_OUT = _DEBTMP
    O._release_json = lambda token="": release
    O._http_get_bytes = fake_http
    O._run_cmd = fake_run
    return calls


def _apt_calls(calls):
    return [c for c in calls["run"] if "apt-get install" in c]


parsed = O._parse_sums(
    "坏行不该崩\n"
    + "0" * 64 + "  python3-nopass-agent_0.1.0-1_all.deb\n"
    + "1" * 64 + " *python3-nopass-agent-connector-wecom_0.1.0-1_all.deb\n"
    + "2" * 64 + "  dist/python3-nopass-agent_0.1.0-1_all.deb\n"
)
check("SHA256SUMS 解析：跳过坏行、剥 * 前缀、只留文件名",
      set(parsed) == {"python3-nopass-agent_0.1.0-1_all.deb",
                      "python3-nopass-agent-connector-wecom_0.1.0-1_all.deb"}, parsed)

# 包名互为前缀：连接器名必须归到各自包，不能被主体包吃掉；老固定名与无关文件不入选
picked = O._pick_assets(_release(
    _names() + ["python3-nopass-agent_all.deb", "README.md"]
))
check("资产挑选：四个版本名各归各包，前缀不串、老固定名不认",
      set(picked) == set(O.DEB_PKGS) | {O.RELEASE_SUMS}
      and picked["python3-nopass-agent"][0] == f"python3-nopass-agent_{_VER}_all.deb"
      and picked["python3-nopass-agent-connector-wecom"][0]
      == f"python3-nopass-agent-connector-wecom_{_VER}_all.deb", sorted(picked))

calls = _patch(_release(_names()[:-1]))
r = O.cmd_update()
check("缺 SHA256SUMS 时中止且不调用 apt",
      "缺少资产" in r and not _apt_calls(calls), r)

calls = _patch(_release([n for n in _names() if "wecom" not in n]))
r = O.cmd_update()
check("缺连接器包时中止且不调用 apt",
      "缺少资产" in r and not _apt_calls(calls), r)

bad_sum = {f"python3-nopass-agent_{_VER}_all.deb": "f" * 64}
calls = _patch(_release(_names()), bad=bad_sum)
r = O.cmd_update()
check("摘要不符时中止安装、不落盘不动系统",
      "校验不符" in r and not _apt_calls(calls), r)

calls = _patch(_release(_names()))
r = O.cmd_update()
apt = _apt_calls(calls)
joined = "\n".join(calls["run"])
check("正常路径：一次 apt 装上全部包",
      len(apt) == 1 and all(f"{p}_{_VER}_all.deb" in apt[0] for p in O.DEB_PKGS), apt[:1])
check("正常路径：同版本重装带 --reinstall", apt and "--reinstall" in apt[0], apt[:1])
check("release 通道允许降级，便于从 develop 切回",
      apt and "--allow-downgrades" in apt[0], apt[:1])
check("默认走 release 通道", "通道: release" in r, r[:80])
check("不再从源码打包：命令里没有 git / build_debs",
      "git" not in joined and "build_debs" not in joined, joined[:200])
check("重启仍是延迟异步执行", "sleep 5" in joined, joined[:200])
check("结果里带版本变化与下载落点",
      f"已下载并校验 {len(O.DEB_PKGS)} 个包" in r and f"{_VER} -> {_VER}" in r, r)


def _http_404(url, token="", accept="application/octet-stream", timeout=120):
    raise _HTTPError(url, 404, "Not Found", None, None)


O._http_get_bytes = _http_404
O._release_json = _real_release
try:
    r = O.cmd_update()
finally:
    O._http_get_bytes = _real_http
check("没有正式 Release 时如实说明，不瞎装", "还没有发布" in r, r)

calls = _patch(_release(_names()))
r = O.cmd_update({"UPDATE_CHANNEL": "nightly"})
check("UPDATE_CHANNEL 非法时明确报错且不访问网络、不执行任何命令",
      "UPDATE_CHANNEL" in r and not calls["run"] and not calls["urls"], r)

print()
print()
print("== /update 只升级已安装连接器")
_CORE = "python3-nopass-agent"
_WECOM = "python3-nopass-agent-connector-wecom"
_DINGTALK = "python3-nopass-agent-connector-dingtalk"
_FEISHU = "python3-nopass-agent-connector-feishu"
_INST_SUBSET = {_CORE: _VER, _FEISHU: _VER}

calls = _patch(_release(_names()), installed_pkgs=_INST_SUBSET)
r = O.cmd_update()
apt = _apt_calls(calls)
check("只安装主体和已安装连接器，未安装连接器不装",
      len(apt) == 1
      and f"{_CORE}_{_VER}_all.deb" in apt[0]
      and f"{_FEISHU}_{_VER}_all.deb" in apt[0]
      and _WECOM not in apt[0] and _DINGTALK not in apt[0]
      and "已下载并校验 2 个包" in r, r)

sub_names = [f"{_CORE}_{_VER}_all.deb", f"{_FEISHU}_{_VER}_all.deb",
             O.RELEASE_SUMS]
calls = _patch(_release(sub_names), installed_pkgs=_INST_SUBSET)
r = O.cmd_update()
apt = _apt_calls(calls)
check("Release 不带未安装连接器资产也能正常更新",
      len(apt) == 1 and f"{_FEISHU}_{_VER}_all.deb" in apt[0]
      and "缺少资产" not in r, r)

missing_installed = [f"{_CORE}_{_VER}_all.deb", f"{_WECOM}_{_VER}_all.deb",
                     O.RELEASE_SUMS]
calls = _patch(_release(missing_installed), installed_pkgs=_INST_SUBSET)
r = O.cmd_update()
check("已安装连接器缺资产时中止，不落盘不动系统",
      "缺少资产" in r and _FEISHU in r and not _apt_calls(calls), r)

print()
print("== /update 一并升级已安装插件，不安装未安装插件")
_PLUG = "nopass-agent-plugin-anti-cheating-assistant"
_OTHER = "nopass-agent-plugin-other-demo"
_PLUG_VER = "1.1.0"

calls = _patch(
    _release(_names() + [
        f"{_PLUG}_{_PLUG_VER}_all.deb",
        f"{_OTHER}_{_PLUG_VER}_all.deb",
    ]),
    installed_plugins={_PLUG: "1.0.0"},
)
r = O.cmd_update()
apt = _apt_calls(calls)
check("已安装插件随核心包一起升级，未安装插件不装",
      len(apt) == 1
      and f"{_PLUG}_{_PLUG_VER}_all.deb" in apt[0]
      and _OTHER not in apt[0]
      and f"已下载并校验 {len(O.DEB_PKGS) + 1} 个包" in r
      and f"{_PLUG} 1.0.0 -> 1.1.0" in r, r)
check("插件升级仍然只装一次，不拆成多次 apt",
      len(apt) == 1 and "--reinstall" in apt[0], apt[:1])

bad_plugin_sum = {f"{_PLUG}_{_PLUG_VER}_all.deb": "f" * 64}
calls = _patch(
    _release(_names() + [f"{_PLUG}_{_PLUG_VER}_all.deb"]),
    bad=bad_plugin_sum,
    installed_plugins={_PLUG: "1.0.0"},
)
r = O.cmd_update()
check("插件摘要不符时中止安装、不落盘不动系统",
      "校验不符" in r and not _apt_calls(calls), r)

calls = _patch(
    _release(_names() + [f"{_PLUG}_1.0.0_all.deb"]),
    installed_plugins={_PLUG: "1.0.0"},
)
r = O.cmd_update()
apt = _apt_calls(calls)
check("已安装插件同版本跳过，只重装核心包",
      len(apt) == 1 and _PLUG not in apt[0]
      and f"已下载并校验 {len(O.DEB_PKGS)} 个包" in r, r)

calls = _patch(_release(_names()), installed_plugins={_PLUG: "1.0.0"})
r = O.cmd_update()
apt = _apt_calls(calls)
check("Release 没带已安装插件的新包时核心照常升级，插件保持不动",
      len(apt) == 1 and all(pkg in apt[0] for pkg in O.DEB_PKGS)
      and "缺少资产" not in r and f"已下载并校验 {len(O.DEB_PKGS)} 个包" in r, r)

calls = _patch(
    _release(_names() + [f"{_PLUG}_{_PLUG_VER}_arm64.deb"]),
    installed_plugins={_PLUG: "1.0.0"},
    host_arch="amd64",
)
r = O.cmd_update()
apt = _apt_calls(calls)
check("插件非 all 包架构不匹配时不装",
      len(apt) == 1 and _PLUG not in apt[0], r)

calls = _patch(
    _release(_names() + [f"{_PLUG}_{_PLUG_VER}_arm64.deb"]),
    installed_plugins={_PLUG: "1.0.0"},
    host_arch="arm64",
)
r = O.cmd_update()
apt = _apt_calls(calls)
check("插件非 all 包架构匹配时随核心升级",
      len(apt) == 1 and f"{_PLUG}_{_PLUG_VER}_arm64.deb" in apt[0], r)

print("== /update develop 通道：拉 main 源码编译 ==")
_DEVROOT = tempfile.mkdtemp(prefix="nopass-develop-")
_DEVREPO = os.path.join(_DEVROOT, "repo")
_DEVBUILD_OUT = os.path.join(_DEVROOT, "out")
O.DEB_OUT = _DEVBUILD_OUT
O.UPDATE_DIR = _DEVREPO
_dcalls = {"run": [], "release": []}


def _fake_develop_run(cmd, timeout=None):
    _dcalls["run"].append(cmd)
    if cmd.startswith("git clone"):
        os.makedirs(os.path.join(_DEVREPO, ".git"))
        return _FakeRun(0, "", "")
    if "rev-parse --short HEAD" in cmd:
        return _FakeRun(0, "abc1234\n", "")
    if cmd.startswith("env -u NOPASS_VER"):
        dest = [t.split("=", 1)[1].strip("'\"")
                for t in cmd.split() if t.startswith("NOPASS_OUT=")][0]
        for pkg in O.DEB_PKGS:
            with open(os.path.join(dest, f"{pkg}_{_VER}_all.deb"), "w") as fh:
                fh.write("fake")
        return _FakeRun(0, "五包全部完成\n", "")
    if cmd.startswith("dpkg-query"):
        if "nopass-agent-plugin-*" in cmd:
            return _FakeRun(0, "".join(
                f"{p}\t0.1.0-2~dev.20261227100000.abc1234\t"
                "install ok installed\n" for p in O.DEB_PKGS
            ))
        return _FakeRun(0, "0.1.0-2~dev.20261227100000.abc1234\n", "")
    return _FakeRun(0, "", "")


def _fake_release_boom(token=""):
    _dcalls["release"].append(token)
    raise AssertionError("develop 通道不应访问 GitHub Release")


O._run_cmd = _fake_develop_run
O._release_json = _fake_release_boom

r = O.cmd_update({"UPDATE_CHANNEL": "develop"})
dev_joined = "\n".join(_dcalls["run"])
dev_apt = [c for c in _dcalls["run"] if "apt-get install" in c]
check("develop 通道先 clone main 分支",
      "git clone --depth 1 --single-branch --branch main" in dev_joined, dev_joined[:300])
check("develop 通道调用打包器从源码构建",
      "env -u NOPASS_VER" in dev_joined
      and f"NOPASS_SRC={_DEVREPO}/src" in dev_joined
      and f"packaging/build_debs.py" in dev_joined, dev_joined[:500])
check("develop 通道不访问 Release 元数据", not _dcalls["release"], _dcalls["release"])
check("develop 通道安装本地编译出的全部包",
      len(dev_apt) == 1 and all(pkg in dev_apt[0] for pkg in O.DEB_PKGS)
      and "--reinstall" in dev_apt[0], dev_apt[:1])
check("develop 通道不走降级标志", dev_apt and "--allow-downgrades" not in dev_apt[0], dev_apt[:1])
check("develop 结果带通道、编译产物与版本变化",
      "通道: develop" in r and f"已编译 main 并生成 {len(O.DEB_PKGS)} 个包" in r
      and " -> 0.1.0-2~dev.20261227100000.abc1234" in r, r)
check("develop 重启仍是延迟异步执行", "sleep 5" in dev_joined, dev_joined[-300:])

_dcalls["run"].clear()
r = O.cmd_update({"UPDATE_CHANNEL": "develop"})
dev_joined2 = "\n".join(_dcalls["run"])
check("develop 已有仓库时 fetch + checkout main 最新提交",
      "remote set-url origin" in dev_joined2
      and "fetch --depth 1 origin main" in dev_joined2
      and "checkout -f -B main FETCH_HEAD" in dev_joined2
      and "已更新 main 分支: abc1234" in r, r[:400])

_dcalls["run"].clear()


def _fake_develop_plugin_run(cmd, timeout=None):
    _dcalls["run"].append(cmd)
    if cmd.startswith("git clone"):
        os.makedirs(os.path.join(_DEVREPO, ".git"), exist_ok=True)
        return _FakeRun(0, "", "")
    if "rev-parse --short HEAD" in cmd:
        return _FakeRun(0, "abc1234\n", "")
    if cmd.startswith("env -u NOPASS_VER"):
        dest = [t.split("=", 1)[1].strip("'\"")
                for t in cmd.split() if t.startswith("NOPASS_OUT=")][0]
        for pkg in O.DEB_PKGS:
            with open(os.path.join(dest, f"{pkg}_{_VER}_all.deb"), "w") as fh:
                fh.write("fake")
        for pkg in (_PLUG, _OTHER):
            with open(os.path.join(dest, f"{pkg}_1.2.0_all.deb"), "w") as fh:
                fh.write("fake")
        return _FakeRun(0, "四包 + 2 个插件包全部完成\n", "")
    if cmd.startswith("dpkg-query"):
        if "nopass-agent-plugin-*" in cmd:
            return _FakeRun(
                0,
                f"{_CORE}\t{_VER}\tinstall ok installed\n"
                f"{_FEISHU}\t{_VER}\tinstall ok installed\n"
                f"{_PLUG}\t1.0.0\tinstall ok installed\n",
            )
        return _FakeRun(0, "0.1.0-2~dev.20261227100000.abc1234\n", "")
    return _FakeRun(0, "", "")


O._run_cmd = _fake_develop_plugin_run
_dcalls["run"].clear()
r = O.cmd_update({"UPDATE_CHANNEL": "develop"})
dev_plugin_apt = [c for c in _dcalls["run"] if "apt-get install" in c]
check("develop 通道只升级已安装连接器与插件，未安装的不装",
      len(dev_plugin_apt) == 1
      and f"{_CORE}_{_VER}_all.deb" in dev_plugin_apt[0]
      and f"{_FEISHU}_{_VER}_all.deb" in dev_plugin_apt[0]
      and _WECOM not in dev_plugin_apt[0] and _DINGTALK not in dev_plugin_apt[0]
      and f"{_PLUG}_1.2.0_all.deb" in dev_plugin_apt[0]
      and _OTHER not in dev_plugin_apt[0]
      and "将升级已安装插件" in r, r)

# 打包失败时不得进入安装阶段
_dcalls["run"].clear()


def _fake_build_fail(cmd, timeout=None):
    _dcalls["run"].append(cmd)
    if cmd.startswith("env -u NOPASS_VER"):
        return _FakeRun(1, "", "build boom")
    if cmd.startswith("dpkg-query"):
        return _FakeRun(0, "0.1.0-2~dev.20261227000000.old\n", "")
    return _FakeRun(0, "", "")


O._run_cmd = _fake_build_fail
r = O.cmd_update({"UPDATE_CHANNEL": "develop"})
check("develop 打包失败时中止且不调用 apt",
      "打包失败" in r and not [c for c in _dcalls["run"] if "apt-get install" in c], r)

O._run_cmd, O._http_get_bytes, O._release_json = _real_run, _real_http, _real_release
O.DEB_OUT = _real_debout
O.UPDATE_DIR = _real_updatedir


print("== 会话键与 sethome ==")
O._STORE = O.MemoryStore()
ident_ctx = ctx(bot_id="bot_A", corp_id="corp_X", user_id="staff_9")
check("会话键由 channel+bot_id+corp_id+user_id 组成",
      O._session_key(ident_ctx) == "飞书:bot_A:corp_X:staff_9",
      O._session_key(ident_ctx))
O._STORE.append(O._legacy_session_key(ident_ctx), "user", "旧历史")
check("存量旧键有历史时继续沿用以避免丢上下文",
      O._active_session_key(ident_ctx) == O._legacy_session_key(ident_ctx),
      O._active_session_key(ident_ctx))
_home_bak = O.HOME_FILE
_home_tmp = tempfile.mktemp(suffix=".json")
O.HOME_FILE = _home_tmp
try:
    r = O.cmd_sethome({
        "channel": "企业微信", "chat_id": "", "sender": "u1",
        "user_id": "u1", "bot_id": "wc_A", "corp_id": "",
    })
    home = json.load(open(O.HOME_FILE, encoding="utf-8"))
    check("单聊无 chatid 也能 sethome，并保存 target_id/完整身份",
          "已把" in r and home.get("target_id") == "u1"
          and home.get("user_id") == "u1"
          and home.get("bot_id") == "wc_A"
          and home.get("session_key") == "企业微信:wc_A::u1", (r, home))
finally:
    O.HOME_FILE = _home_bak
    try:
        os.remove(_home_tmp)
    except OSError:
        pass

print("== probe 交给 sh -c ==")
pipe_calls = []
O._sandbox_shell = lambda argv, c: pipe_calls.append(argv) or "ok"
O._exec_probe("ps aux | grep nginx", ctx())
check("probe 管道命令整条交给 sh -c",
      pipe_calls == [["sh", "-c", "ps aux | grep nginx"]], pipe_calls)

print("== 工具回执 prompt 续跑 ==")
GUIDE = {"calls": [], "nested": 0, "context_seen": False}
GUIDE_OUTPUTS = {
    "business": {
        "business_name": "商户收款", "business_process": "用户扫码付款给商户",
        "std_info": [{
            "step_no": 1, "step_name": "扫码", "carrier": 1,
            "from_role": "用户", "to_role": "商户", "from_controllable": True,
            "to_controllable": False, "other_visible_roles": [],
            "from_multiple": False, "to_multiple": False,
        }],
    },
    "risks": [{"step_id": 1, "step_no": 1, "step_name": "扫码",
              "risk_detail": [{"risk_name": "伪造", "risk_scheme": "伪造"}]}],
    "solution": {"output": "建议接入风控与限额。"},
}


def _guide(args, _ctx):
    materials = dict(args.get("materials") or {})
    GUIDE["calls"].append(materials)
    missing = [g for g in ("business", "risks", "solution") if g not in materials]
    if missing:
        return json.dumps({
            "ok": False, "missing": missing, "invalid": [],
            "prompt": "【%s 节点 prompt】按契约只输出 %s JSON" % (missing[0], missing[0]),
            "coverage": {},
        }, ensure_ascii=False)
    return json.dumps({"ok": True, "missing": [], "invalid": [], "prompt": "",
                       "coverage": {"gates": 3}}, ensure_ascii=False)


O.default_registry().register({
    "type": "function",
    "function": {
        "name": "guide",
        "description": "风险诊断向导",
        "parameters": {"type": "object", "properties": {
            "session_id": {"type": "string"},
            "materials": {"type": "object"},
        }},
    },
}, handler=_guide, source="test")


def guide_chat(messages, cfg, mock, allow_tools=True):
    last = messages[-1]
    body = str(last.get("content") or "")
    if last.get("role") == "user" and "节点 prompt】" in body:
        GUIDE["nested"] += 1
        if "【对话上下文】" in body and "帮我诊断收款业务" in body:
            GUIDE["context_seen"] = True
        gate = body.split("【")[1].split(" ")[0]
        return {"role": "assistant", "content": json.dumps(
            GUIDE_OUTPUTS[gate], ensure_ascii=False)}
    if last.get("role") == "tool":
        return {"role": "assistant", "content": "已按向导完成"}
    return tool_msg("guide", call_id="g%d" % (len(GUIDE["calls"]) + 1),
                    materials={})


def guide_reset():
    GUIDE["calls"].clear()
    GUIDE["nested"] = 0
    GUIDE["context_seen"] = False


def last_tool_receipt():
    for m in reversed(O.store().history("飞书:oc_1")):
        if m.get("role") == "tool":
            try:
                return json.loads(m.get("content") or "")
            except (TypeError, ValueError):
                return m.get("content")
    return None


# 默认不开：回执原样进历史，不替模型跑节点
reset()
guide_reset()
O.chat = guide_chat
O.respond("帮我诊断收款业务", ctx(cfg={"AGENT_TOOLS": "guide"}))
r = last_tool_receipt()
check("未开 AGENT_PROMPT_LOOP 时只调一次工具",
      len(GUIDE["calls"]) == 1 and GUIDE["nested"] == 0, (GUIDE, r))
check("未开启时回执原样带着 prompt 进历史",
      isinstance(r, dict) and r.get("prompt") and "prompt_loop" not in r, r)

# 开启：按 missing 依次回填，三关跑完再收尾
reset()
guide_reset()
O.chat = guide_chat
O.respond("帮我诊断收款业务", ctx(
    cfg={"AGENT_TOOLS": "guide", "AGENT_PROMPT_LOOP": "1"}))
r = last_tool_receipt()
check("开启后按三关各调一次工具", len(GUIDE["calls"]) == 4, GUIDE["calls"])
check("回填材料按 missing[0] 逐关累积",
      GUIDE["calls"][1].get("business") == GUIDE_OUTPUTS["business"]
      and GUIDE["calls"][2].get("risks") == GUIDE_OUTPUTS["risks"]
      and GUIDE["calls"][3].get("solution") == GUIDE_OUTPUTS["solution"],
      GUIDE["calls"])
check("节点 prompt 拼上了对话上下文",
      GUIDE["context_seen"] and GUIDE["nested"] == 3, GUIDE)
check("最终回执保留 ok 并带最后一关产出",
      isinstance(r, dict) and r.get("ok") is True
      and r.get("prompt_loop", {}).get("rounds") == 3
      and r.get("prompt_loop", {}).get("last_gate") == "solution"
      and r.get("prompt_loop", {}).get("output") == GUIDE_OUTPUTS["solution"], r)
check("续跑不把节点 prompt 写进会话历史",
      all("节点 prompt" not in str(m.get("content") or "")
          for m in O.store().history("飞书:oc_1")), O.store().history("飞书:oc_1"))

# 模型不按契约吐 JSON：停下并如实标记，不假成功
reset()
guide_reset()
O.chat = lambda messages, cfg, mock, allow_tools=True: (
    {"role": "assistant", "content": "我不确定，先问问你"}
    if messages[-1].get("role") == "user" and "节点 prompt】" in
    str(messages[-1].get("content") or "")
    else guide_chat(messages, cfg, mock, allow_tools))
O.respond("帮我诊断收款业务", ctx(
    cfg={"AGENT_TOOLS": "guide", "AGENT_PROMPT_LOOP": "1"}))
r = last_tool_receipt()
check("模型没吐 JSON 时不回填材料",
      len(GUIDE["calls"]) == 1 and GUIDE["nested"] == 0, GUIDE)
check("解析失败标记 json_invalid",
      isinstance(r, dict) and r.get("prompt_loop", {}).get("stopped") == "json_invalid",
      r)

# 轮数上限：跑满 AGENT_PROMPT_LOOP_MAX 就停，不无限续
reset()
guide_reset()
O.chat = guide_chat
O.respond("帮我诊断收款业务", ctx(
    cfg={"AGENT_TOOLS": "guide", "AGENT_PROMPT_LOOP": "1",
         "AGENT_PROMPT_LOOP_MAX": "1"}))
r = last_tool_receipt()
check("续跑轮数按 AGENT_PROMPT_LOOP_MAX 收口",
      len(GUIDE["calls"]) == 2 and GUIDE["nested"] == 1
      and isinstance(r, dict)
      and r.get("prompt_loop", {}).get("stopped") == "round_limit", (GUIDE, r))

# 模型自报没理解透、要追问：停下来交给宿主问用户，不重跑同一关
reset()
guide_reset()


def follow_up_chat(messages, cfg, mock, allow_tools=True):
    last = messages[-1]
    body = str(last.get("content") or "")
    if last.get("role") == "user" and "节点 prompt】" in body:
        GUIDE["nested"] += 1
        return {"role": "assistant", "content": json.dumps({
            "business_name": "商户收款", "business_process": "",
            "std_info": [], "is_ai_complete": 0,
            "follow_up_question": "资金是实时到账还是T+1？",
        }, ensure_ascii=False)}
    if last.get("role") == "tool":
        return {"role": "assistant", "content": "资金是实时到账还是T+1？"}
    return tool_msg("guide", call_id="f1", materials={})


O.chat = follow_up_chat
actions = O.respond("帮我诊断收款业务", ctx(
    cfg={"AGENT_TOOLS": "guide", "AGENT_PROMPT_LOOP": "1"}))
r = last_tool_receipt()
check("追问信号不触发重跑同一关",
      len(GUIDE["calls"]) == 1 and GUIDE["nested"] == 1
      and isinstance(r, dict)
      and r.get("prompt_loop", {}).get("stopped") == "follow_up"
      and "T+1" in json.dumps(r, ensure_ascii=False), (GUIDE, r))
check("追问时未放行材料仍攒在回执里",
      isinstance(r, dict)
      and r.get("prompt_loop", {}).get("materials", {}).get("business", {})
      .get("follow_up_question") == "资金是实时到账还是T+1？", r)
check("追问直接回到用户",
      len(actions) == 1 and "T+1" in actions[0]["text"], actions)

# 契约识别：已放行、缺 missing、非 JSON 都不触发
check("已放行的回执不触发续跑",
      O._parse_prompt_receipt('{"ok": true, "missing": [], "prompt": ""}') is None)
check("只有 prompt 没有 missing 不触发续跑",
      O._parse_prompt_receipt('{"prompt": "下一关"}') is None)
check("普通工具回执不触发续跑",
      O._parse_prompt_receipt("内存还很充足") is None)
check("JSON 抽取兼容数组与代码块",
      O._extract_json_value("[1, 2]") == [1, 2]
      and O._extract_json_value("```json\n{\"a\": 1}\n```") == {"a": 1}
      and O._extract_json_value("先说明\n{\"a\": 1}\n后说明") == {"a": 1}
      and O._extract_json_value("没有 JSON") is None)

# 材料形状按工具 inputSchema 对齐：solution 关材料是 output 字符串，不是对象
check("string 材料按 schema 拆掉 output 包装",
      O._coerce_gate_value({"output": "建议"}, "string") == "建议"
      and O._coerce_gate_value({"唯一键": "文本"}, "string") == "文本"
      and O._coerce_gate_value({"a": 1}, "string") == {"a": 1}
      and O._coerce_gate_value("已是字符串", "string") == "已是字符串")
check("array 材料按 schema 拆掉单键包装",
      O._coerce_gate_value({"steps": [1]}, "array") == [1]
      and O._coerce_gate_value([1, 2], "array") == [1, 2]
      and O._coerce_gate_value({"a": 1, "b": 2}, "array") == {"a": 1, "b": 2})
check("schema 未声明时原样交",
      O._coerce_gate_value({"output": "x"}, None) == {"output": "x"})

# 端到端：工具 schema 声明 solution 为 string 时回填的是字符串
SCHEMA_GUIDE = {"calls": []}


def _guide_str(args, _ctx):
    materials = dict(args.get("materials") or {})
    SCHEMA_GUIDE["calls"].append(materials)
    if isinstance(materials.get("solution"), str) and materials["solution"]:
        return json.dumps({"ok": True, "missing": [], "invalid": [], "prompt": ""},
                          ensure_ascii=False)
    return json.dumps({
        "ok": False,
        "missing": [g for g in ("business", "risks", "solution") if g not in materials],
        "invalid": [], "prompt": "【solution 节点 prompt】只输出 solution JSON",
    }, ensure_ascii=False)


O.default_registry().register({
    "type": "function",
    "function": {
        "name": "guide_str",
        "description": "声明 string 型材料的向导",
        "parameters": {"type": "object", "properties": {
            "materials": {"type": "object", "properties": {
                "business": {"type": "object"},
                "risks": {"type": "array"},
                "solution": {"type": "string"},
            }},
        }},
    },
}, handler=_guide_str, source="test")

reset()


def str_chat(messages, cfg, mock, allow_tools=True):
    last = messages[-1]
    body = str(last.get("content") or "")
    if last.get("role") == "user" and "节点 prompt】" in body:
        return {"role": "assistant",
                "content": json.dumps(GUIDE_OUTPUTS["solution"], ensure_ascii=False)}
    if last.get("role") == "tool":
        return {"role": "assistant", "content": "完成"}
    return tool_msg("guide_str", call_id="s1", materials={})


O.chat = str_chat
O.respond("帮我诊断收款业务", ctx(
    cfg={"AGENT_TOOLS": "guide_str", "AGENT_PROMPT_LOOP": "1"}))
check("工具声明 string 时回填字符串而非对象",
      SCHEMA_GUIDE["calls"] and SCHEMA_GUIDE["calls"][-1].get("solution")
      == GUIDE_OUTPUTS["solution"]["output"], SCHEMA_GUIDE["calls"])
check("补齐后工具放行", last_tool_receipt().get("ok") is True, last_tool_receipt())

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)