import importlib
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

# 测试不依赖部署环境：config 只在服务端存在，这里给个空实现
if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    sys.modules["config"] = _stub

import orchestrator as O
import nopass_agent as PA

# 本机没有部署目录，把执行层的 cwd 指到可写位置
PA.SYS_CWD = "/tmp"

STATE = {"out": "好的"}
O.chat = lambda messages, cfg, mock: STATE["out"]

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
        "cfg": {}, "mock": True, "channel": "飞书", "chat_id": "oc_1",
        "sender": "u1", "allow_shell": True, "local_trust": True,
    }
    base.update(kw)
    return base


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
STATE["out"] = "/sys rm -rf /tmp/pa-noop"
r = O.respond("帮我清一下", ctx(confirm_supported=False))
check("不支持确认时回普通文本", len(r) == 1 and r[0]["type"] == "text"
      and "/sys rm -rf /tmp/pa-noop" in r[0]["text"], r)
check("不附命令注解", "没有执行" not in r[0]["text"], r)
check("不支持时不登记 pending", len(O._PENDING) == 0)

print("== 确认：渠道支持 ==")
reset()
STATE["out"] = "/sys rm -rf /tmp/pa-noop"
r = O.respond("帮我清一下", ctx(confirm_supported=True))
check("返回 confirm 动作", len(r) == 1 and r[0]["type"] == "confirm", r)
check("pending 已登记", r and r[0]["id"] in O._PENDING)
check("动作字段完整", r and set(r[0]) == {"type", "id", "text", "yes", "no"}, r)
pid = r[0]["id"]

r2 = O.on_choice(ctx(chat_id="oc_2"), pid)
check("跨会话点击被丢弃", r2 == [])
check("pending 一次性消费", pid not in O._PENDING)

print("== 确认：接受执行 ==")
reset()
STATE["out"] = "/sys echo confirm-ok"
r = O.respond("x", ctx(confirm_supported=True))
res = O.on_choice(ctx(), r[0]["id"])
check("接受后真正执行", len(res) == 1 and "confirm-ok" in res[0]["text"], res)

print("== 确认：拒绝 ==")
reset()
STATE["out"] = "/sys echo nope"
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


def cap_chat(messages, cfg, mock):
    captured["system"] = messages[0]["content"]
    return "ok"


O.chat = cap_chat
reset()
os.environ["NOPASS_EXTENSION"] = "nopass_ext_demo"
O.respond("普通聊天", ctx())
check("扩展可注入上下文", "RAG标记" in captured.get("system", ""), captured.get("system", "")[:80])

reset()
os.environ["NOPASS_EXTENSION"] = "no_such_module_xyz"
O.chat = lambda messages, cfg, mock: "ok"
r = O.respond("普通聊天", ctx())
check("扩展加载失败不影响本体", bool(r) and r[0]["type"] == "text")
check("失败后按无扩展处理", O.extension() is None)

print("== 存储 ==")
reset()
O.chat = lambda messages, cfg, mock: "ok"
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
        "    def append(self, k, role, content):\n"
        "        self.d.setdefault(k, []).append({'role': role, 'content': content})\n"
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


def cap_chat(messages, cfg, mock):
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
STATE["out"] = "/sys echo step-one"
chat_calls = {"n": 0}


def count_chat(m, cfg, mock):
    chat_calls["n"] += 1
    return STATE["out"]


O.chat = count_chat
r = O.respond("分步做一下", ctx(confirm_supported=True))
calls_before = chat_calls["n"]
res = O.on_choice(ctx(confirm_supported=True), r[0]["id"])
hist = O.store().history("飞书:oc_1")
check("命令以 user 旁白入历史", any(x["role"] == "user" and "【已执行命令】/sys echo step-one" in x["content"] for x in hist), hist)
check("结果以 assistant 旁白入历史", any(x["role"] == "assistant" and "【命令执行结果】" in x["content"] and "step-one" in x["content"] for x in hist), hist)
check("当条只回显结果", len(res) == 1 and "step-one" in res[0]["text"], res)
check("确认当下不额外调模型", chat_calls["n"] == calls_before, chat_calls)

# 历史回写异常不阻断命令结果：模拟后端 append 抛错
reset()
STATE["out"] = "/sys echo boom"
boom = O.store()
boom.append = lambda *a: (_ for _ in ()).throw(RuntimeError("后端抖动"))
r = O.respond("x", ctx(confirm_supported=True))
res = O.on_choice(ctx(confirm_supported=True), r[0]["id"])
check("回写失败仍回显命令结果", len(res) == 1 and "boom" in res[0]["text"], res)

print("== 受控探测 ==")
reset()
sandbox_calls = []


def fake_sandbox(argv, ctx):
    sandbox_calls.append(argv)
    return "[sandbox] " + " ".join(argv)


O._sandbox_shell = fake_sandbox

# 直连 /probe：白名单内命令进隔离单元，收到的是 argv
r = O.respond("/probe free -m", ctx())
check("白名单内命令走受控探测", len(r) == 1 and "[sandbox] free -m" in r[0]["text"], r)
check("隔离单元收到 argv", sandbox_calls == [["free", "-m"]], sandbox_calls)

# 白名单外命令拒绝，不进隔离单元
r = O.respond("/probe apt-get install cowsay", ctx())
check("白名单外命令拒绝", len(r) == 1 and "不在受控探测允许" in r[0]["text"], r)
check("拒绝时不调隔离单元", sandbox_calls == [["free", "-m"]], sandbox_calls)

# 复合命令绕过：分号后接出网工具，首词白名单也必须拒绝
r = O.respond("/probe ps aux; curl -s http://169.254.169.254/", ctx())
check("复合命令拒绝", len(r) == 1 and "不在受控探测允许" in r[0]["text"], r)
check("复合命令不调隔离单元", sandbox_calls == [["free", "-m"]], sandbox_calls)

# 未授权发送者：复用 /sys 白名单，直发 /probe 也拒绝
r = O.respond("/probe ps aux", ctx(local_trust=False, sender="stranger"))
check("未授权发送者被拒", len(r) == 1 and "命令通道需要授权" in r[0]["text"], r)
check("未授权不调隔离单元", sandbox_calls == [["free", "-m"]], sandbox_calls)

# 提议解析：/probe 与 /sys 各自归类，混合解释文字不算提议
check("probe 提议归类", O._proposed("/probe ps aux") == ("probe", "/probe ps aux"))
check("sys 提议归类", O._proposed("/sys df -h") == ("sys", "/sys df -h"))
check("混解释文字不算提议", O._proposed("我看下 /probe ps aux 可以吗") is None)
check("sys 混运维命令仍可提议", O._proposed("/sys df -h\n/status") == ("sys", "/sys df -h\n/status"))

# 模型提议 /probe，确认卡片登记为 probe；接受后在隔离单元执行并回写历史
reset()
O._sandbox_shell = fake_sandbox
sandbox_calls.clear()
STATE["out"] = "/probe ps aux"
r = O.respond("看下进程", ctx(confirm_supported=True))
check("probe 提议出确认卡片", len(r) == 1 and r[0]["type"] == "confirm", r)
pid = r[0]["id"]
kind = O._PENDING[pid][0]
check("pending 登记为 probe", kind == "probe", kind)

res = O.on_choice(ctx(confirm_supported=True), pid)
hist = O.store().history("飞书:oc_1")
check("接受后在隔离单元执行", sandbox_calls == [["ps", "aux"]], sandbox_calls)
check("probe 命令入历史", any(x["role"] == "user" and "【已执行命令】/probe ps aux" in x["content"] for x in hist), hist)
check("probe 结果入历史", any(x["role"] == "assistant" and "【命令执行结果】" in x["content"] and "ps aux" in x["content"] for x in hist), hist)
check("当条只回显探测结果", len(res) == 1 and "[sandbox] ps aux" in res[0]["text"], res)

# argv 解析：首词白名单放行；复合元字符、非白名单首词返回 None
check("解析放行只读命令", O._probe_parse("free -m") == ["free", "-m"])
check("解析拒绝管道", O._probe_parse("ps aux | grep root") is None)
check("解析拒绝重定向", O._probe_parse("echo x >> /etc/hosts") is None)
check("解析拒绝非白名单首词", O._probe_parse("journalctl -u nopass-agent") is None)
check("解析拒绝空命令", O._probe_parse("") is None)

# launch 拼装：mock subprocess.run，校验 argv 直交、属性与环境注入（不碰真实 systemd）
captured = {}
real_run = PA.subprocess.run


def fake_run(launch, **kw):
    captured["launch"] = launch
    captured["kw"] = kw
    class R:
        stdout = "ps-ok"
        stderr = ""
        returncode = 0
    return R()


PA.subprocess.run = fake_run
try:
    out = PA._sandbox_shell(["ps", "aux"], ctx(channel="飞书", chat_id="oc_1"))
finally:
    PA.subprocess.run = real_run
launch = captured["launch"]
check("launch 首段为 sudo systemd-run", launch[0] == "sudo" and launch[1] == "systemd-run", launch)
check("走 argv 不经 sh -c", "/bin/sh" not in launch and "-c" not in launch, launch)
check("带 RuntimeMaxSec", "-p" in launch and "RuntimeMaxSec=60" in launch, launch)
check("注入会话环境", "--setenv" in launch and any("NOPASS_CHANNEL=feishu" in e for e in launch), launch)
check("argv 落在 -- 之后", launch[launch.index("--") + 1:] == ["ps", "aux"], launch)
check("返回 stdout 文本", "ps-ok" in out, out)
check("start_new_session 开启", captured["kw"].get("start_new_session") is True, captured["kw"])

# pending 过期回收：时间戳在元组第 3 位，过期后被清掉
reset()
STATE["out"] = "/sys echo ttl"
r = O.respond("x", ctx(confirm_supported=True))
pid = r[0]["id"]
with O._PENDING_LOCK:
    O._PENDING[pid] = (O._PENDING[pid][0], O._PENDING[pid][1], time.time() - 9999,
                       O._PENDING[pid][3], O._PENDING[pid][4], O._PENDING[pid][5])
O._prune_pending()
check("过期 pending 被回收", pid not in O._PENDING, list(O._PENDING))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)