import importlib
import os
import sys
import tempfile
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
O.respond("hi", ctx(event_id="e1"))
r2 = O.respond("hi", ctx(event_id="e1"))
check("重复投递被去重", r2 == [], r2)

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
        "    def seen(self, t):\n"
        "        return False\n"
        "def open_store():\n"
        "    return S()\n"
    )
reset()
os.environ["NOPASS_STORE"] = "good_store"
check("外部存储可挂载", O.store().name == "sqlite-stub")

# ---- reply 引用：本地索引 ----
print("== 引用索引 ==")
captured = {}


def cap_chat(messages, cfg, mock):
    captured["last_user"] = messages[-1]["content"]
    return "收到"


reset()
O.chat = cap_chat
O.respond("先说一句：服务器磁盘满了", ctx(event_id="old-1"))
O.respond("那这个怎么处理", ctx(event_id="new-1", reply_id="old-1"))
check("命中本地索引时拼入引用原文", "服务器磁盘满了" in captured["last_user"], captured["last_user"])
check("引用块带旁白前缀", captured["last_user"].startswith("【引用消息】"), captured["last_user"])
check("本轮原话保留", "那这个怎么处理" in captured["last_user"], captured["last_user"])

reset()
O.respond("引用一条查不到的", ctx(event_id="new-2", reply_id="missing-9"))
check("本地未命中时降级提示", "未留存其原文" in captured["last_user"], captured["last_user"])

reset()
O.respond("普通聊天", ctx(event_id="new-3"))
check("非 reply 消息原文不动", captured["last_user"] == "普通聊天", captured["last_user"])

reset()
O.respond("引用报文内嵌正文", ctx(event_id="new-4", reply_text="上一条是报表没跑出来"))
check("内嵌引用正文优先使用", "报表没跑出来" in captured["last_user"], captured["last_user"])

# 命令直达与普通聊天入站即登记，可被后续 reply 反查
reset()
O.chat = cap_chat
O.respond("/sys echo old-cmd", ctx(event_id="cmd-1"))
O.respond("接着上一条", ctx(event_id="cmd-2", reply_id="cmd-1"))
check("命令消息也进引用索引", "old-cmd" in captured["last_user"], captured["last_user"])

# 索引条数上限：淘汰最旧
s = O.MemoryStore(index_limit=3)
for i in range(4):
    s.remember("k", f"m{i}", f"内容{i}")
check("索引超条数淘汰最旧", s.recall("k", "m0") is None, s.recall("k", "m0"))
check("索引保留较新条目", s.recall("k", "m3") == "内容3", s.recall("k", "m3"))

# 索引 TTL 过期：ttl=0 让条目立即过期
s = O.MemoryStore(index_ttl=0)
s.remember("k", "t1", "过期内容")
check("TTL 过期后回查不到", s.recall("k", "t1") is None, s.recall("k", "t1"))

# 外部后端缺 remember/recall 时不报错，reply 走降级
reset()
os.environ["NOPASS_STORE"] = "good_store"
O.respond("无索引后端", ctx(event_id="x1"))
O.respond("reply 到无索引后端", ctx(event_id="x2", reply_id="x1"))
check("缺索引后端 reply 走降级", "未留存其原文" in captured["last_user"], captured["last_user"])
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

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)