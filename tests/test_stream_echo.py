"""流式回显的离线回归：文本清理、三条推送触发条件、串行去重。

本机有 sh 与 coreutils，直接跑真实短命令；SYS_CWD 改到临时目录，
避免依赖 /opt/nopass-agent。
"""
import json
import os
import sys
import tempfile
import threading
import time
import types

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

if "config" not in sys.modules:
    _cfg = types.ModuleType("config")
    _cfg.load_config = lambda: {}
    _cfg.load_profile_config = lambda *_a, **_k: {}
    _cfg.profile_allows_shell = lambda cfg: False
    sys.modules["config"] = _cfg

import nopass_agent as NA
import orchestrator as OR

# 命令在临时目录里跑，不依赖部署路径
NA.SYS_CWD = tempfile.mkdtemp(prefix="nopass-stream-")
# 未送达记录也落在临时目录，测试不碰 /var/lib 的真实存档
OR.UNDELIVERED_FILE = os.path.join(NA.SYS_CWD, "undelivered.jsonl")
OR.PUSH_RETRY_GAP = 0        # 重试不等待，保持测试快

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


print("== 文本清理：剥控制序列、回车刷行只留末段 ==")
s = NA._StreamText()
raw = "\x1b[32m[build]\x1b[0m ok\nProgress: 0%\rProgress: 50%\rProgress: 100%\n"
out = s.feed(raw)
check("颜色码被剥掉", "\x1b" not in out and "[32m" not in out, repr(out))
check("普通行保留", "[build] ok" in out, repr(out))
check("进度条只留末段", "Progress: 100%" in out, repr(out))
check("被覆盖的中间态丢弃", "Progress: 0%" not in out and "Progress: 50%" not in out, repr(out))

s2 = NA._StreamText()
check("未换行结尾不提前交出", s2.feed("half") == "" , "feed 返回非空")
check("收尾取出残留", s2.flush() == "half")

s3 = NA._StreamText()
s3.feed("line1\nline2")
check("跨块拼接", s3.flush() == "line2")

# 回归：曾经在每批末尾 rstrip 换行，导致跨批的两行粘成一行
s4 = NA._StreamText()
a = s4.feed("12773\n")
b = s4.feed("12774\n")
check("跨批不吞行尾换行", a + b == "12773\n12774\n", repr(a + b))

print("== 流式执行：边产边交，顺序与退出码 ==")
chunks = []
status = NA._sys_shell_stream("printf 'a\\nb\\n'; echo err 1>&2", {"channel": "飞书"}, chunks.append)
joined = "".join(chunks)
check("正常退出无附加状态", status == "", repr(status))
check("stdout 全到", "a" in joined and "b" in joined, repr(joined))
check("stderr 合流", "err" in joined, repr(joined))

chunks2 = []
status2 = NA._sys_shell_stream("echo boom; exit 3", {}, chunks2.append)
check("非零退出返回 exit 码", status2 == "[exit=3]", repr(status2))

chunks3 = []
status3 = NA._sys_shell_stream("command_that_does_not_exist_xyz", {}, chunks3.append)
check("未知命令按 shell 报错返回非零", status3.startswith("[exit="), repr(status3))

print("== 推送触发：结束即推，且不重复 ==")
sent = []
result = OR._exec_shell("printf 'hello\\n'", {"notify": sent.append, "channel": "飞书"})
check("流式模式返回空串（内容已推完）", result == "", repr(result))
check("结束推送一次", len(sent) == 1, repr(sent))
check("推送内容含输出", sent and "hello" in sent[0], repr(sent))

print("== 推送触发：无输出时给明确交代 ==")
sent2 = []
OR._exec_shell("true", {"notify": sent2.append})
check("无输出也有收尾消息", len(sent2) == 1 and "无输出" in sent2[0], repr(sent2))

print("== 推送触发：满额立即推，不等心跳 ==")
sent3 = []
# 输出长度跨过 4096 字符阈值，应当立刻触发一次推送
OR._exec_shell(
    "python3 -c \"print('x'*5000)\"",
    {"notify": sent3.append},
)
joined3 = "".join(sent3)
check("满额后立即有推送", len(sent3) >= 1, f"{len(sent3)} 条")
check("超阈值输出一条不丢", joined3.count("x") == 5000, f"{joined3.count('x')} 字符")
check("不再出现截断提示", "已截断" not in joined3, repr(joined3[-40:]))

print("== 不丢内容：远超旧上限的长输出完整回显 ==")
sent3b = []
OR._exec_shell(
    "python3 -c \"print('a'*40000)\"",
    {"notify": sent3b.append},
)
joined3b = "".join(sent3b)
check("4 万字符全部回显", joined3b.count("a") == 40000, f"{joined3b.count('a')} 字符")
check("长输出仍满足单条字节上限",
      all(len(s.encode("utf-8")) <= OR.STREAM_PUSH_BYTES for s in sent3b),
      f"最长 {max((len(s.encode('utf-8')) for s in sent3b), default=0)} 字节")

print("== 不丢内容：逐行连续性与顺序 ==")
sent3c = []
OR._exec_shell("seq 1 3000", {"notify": sent3c.append})
rows = [int(t) for t in "".join(sent3c).split("\n") if t.strip()]
check("3000 行完整且顺序正确", rows == list(range(1, 3001)), f"{len(rows)} 行")

print("== 推送触发：无换行的大块输出也边产边推 ==")
stamps = []
t0 = time.time()


def stamped(line):
    stamps.append(time.time() - t0)


OR._exec_shell(
    "python3 -c \"import time,sys; sys.stdout.write('y'*5000); sys.stdout.flush(); time.sleep(2)\"",
    {"notify": stamped},
)
check("首推早于命令结束", bool(stamps) and stamps[0] < 1.5, repr(stamps[:2]))

print("== 推送触发：单条不超过渠道字节上限 ==")
sent5 = []
OR._exec_shell(
    "python3 -c \"print('中'*3000)\"",
    {"notify": sent5.append},
)
limits = [len(s.encode("utf-8")) for s in sent5]
check("每条都不超过 2048 字节", all(n <= OR.STREAM_PUSH_BYTES for n in limits), repr(limits))
check("中文未被切碎（无替换符）", all("\ufffd" not in s for s in sent5), "出现乱码")
check("内容完整可拼接", "".join(s for s in sent5 if "中" in s).count("中") == 3000,
      f"实际 {''.join(sent5).count('中')} 个")

print("== 推送触发：长命令期间的心跳 ==")
sent4 = []
old = OR.HEARTBEAT_SEC
OR.HEARTBEAT_SEC = 1
try:
    OR._exec_shell("sleep 3", {"notify": sent4.append})
finally:
    OR.HEARTBEAT_SEC = old
check("无产出期间有计时回报", any("仍在执行" in s for s in sent4), repr(sent4))
check("结束后仍有收尾", sent4 and "无输出" in sent4[-1], repr(sent4))

print("== 串行：渠道异常不打断执行 ==")
calls = []


def flaky(line):
    calls.append(line)
    raise RuntimeError("渠道抖动")


res = OR._exec_shell("printf 'zzz\\n'", {"notify": flaky})
check("渠道异常不影响返回", res == "", repr(res))
check("异常时仍尝试过推送", len(calls) >= 1, repr(calls))

print("== 渠道拒收：重试成功就当没发生过 ==")
if os.path.exists(OR.UNDELIVERED_FILE):
    os.remove(OR.UNDELIVERED_FILE)      # 隔离前面用例留下的存档
state = {"n": 0}
delivered = []


def half(line):
    state["n"] += 1
    if state["n"] == 1:
        raise RuntimeError("502 Bad Gateway")
    delivered.append(line)


OR._exec_shell("printf 'q\\n'", {"notify": half})
check("偶发抖动不惊动用户", not any("未送达" in s for s in delivered), repr(delivered))
check("重试后内容照常送达", any("q" in s for s in delivered), repr(delivered))

print("== 渠道拒收：反复失败才计一次，并写进收尾消息 ==")
state2 = {"n": 0}
delivered2 = []


def stubborn(line):
    state2["n"] += 1
    if state2["n"] <= 3:        # 第一条内容重试两次仍失败，统计那条才通
        raise RuntimeError("502 Bad Gateway")
    delivered2.append(line)


OR._exec_shell("printf 'q\\n'", {"notify": stubborn})
check("拒收条数写进收尾消息",
      any("渠道拒收 1 条" in s for s in delivered2), repr(delivered2))
check("收尾消息给出原文路径",
      any(OR.UNDELIVERED_FILE in s for s in delivered2), repr(delivered2))

print("== 渠道返回 False（不抛异常）也算拒收 ==")
false_ctx = {"notify": None, "channel": "测试", "chat_id": "false-1"}
false_got = []


def returns_false(line):
    """真实 adapter 的形态：内部吞掉错误，只如实返回 False。"""
    false_got.append(line)
    return False


false_ctx["notify"] = returns_false
OR._exec_shell("printf 'silent-loss\\n'", false_ctx)
check("返回 False 的内容已落盘",
      OR._pending_undelivered(false_ctx) >= 1,
      f"{OR._pending_undelivered(false_ctx)} 条")
check("返回 False 也要在收尾如实交代",
      any("渠道拒收" in s.split("silent-loss")[-1] for s in false_got),
      repr(false_got[-2:]))

print("== 渠道全程挂死：原文落盘，不靠坏通道解释 ==")
dead_got = []

def dead(line):
    dead_got.append(line)
    raise RuntimeError("channel down")


dead_ctx = {"notify": dead, "channel": "测试", "chat_id": "dead-1"}
OR._exec_shell("printf 'critical-line\\n'", dead_ctx)
pending = OR._pending_undelivered(dead_ctx)
check("拒收内容已落盘", pending >= 1, f"{pending} 条")
with open(OR.UNDELIVERED_FILE, encoding="utf-8") as f:
    raw = f.read()
check("落盘保留了原文", "critical-line" in raw, repr(raw[-160:]))

print("== 背压：队列拥塞时命令变慢但内容不丢 ==")
old_q = OR.STREAM_QUEUE_MAX
OR.STREAM_QUEUE_MAX = 2      # 逼出拥塞
try:
    slow_got = []

    def slow(line):
        time.sleep(0.02)
        slow_got.append(line)

    OR._exec_shell(
        "python3 -c \"print('b'*20000)\"",
        {"notify": slow, "channel": "背压", "chat_id": "bp-1"},   # 独立会话，隔离存档
    )
finally:
    OR.STREAM_QUEUE_MAX = old_q
check("拥塞下内容完整", "".join(slow_got).count("b") == 20000,
      f"{''.join(slow_got).count('b')} 字符")
check("拥塞下无丢弃提示", not any("未送达" in s for s in slow_got),
      repr([s for s in slow_got if "未送达" in s]))

print("== 两条命令重叠：同一会话不并发打渠道 ==")
active = {"now": 0, "max": 0}
alock = threading.Lock()


def serial(line):
    with alock:
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
    time.sleep(0.02)
    with alock:
        active["now"] -= 1


serial_ctx = {"notify": serial, "channel": "并发", "chat_id": "s-1"}
ts = [threading.Thread(target=OR._exec_shell, args=("printf 'x\\n'", serial_ctx))
      for _ in range(2)]
[t.start() for t in ts]
[t.join() for t in ts]
check("同会话发送串行", active["max"] == 1, f"最大并发 {active['max']}")

print("== 存档并发写 + 压缩：记录不丢不碎 ==")
OR.UNDELIVERED_FILE = os.path.join(NA.SYS_CWD, "undelivered-race.jsonl")
old_keep = OR.UNDELIVERED_KEEP
OR.UNDELIVERED_KEEP = 20          # 逼出频繁截断重写


def writer(n):
    for i in range(40):
        OR._record_undelivered({"channel": "竞态", "chat_id": str(n)}, f"line-{n}-{i}")


wts = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
[w.start() for w in wts]
[w.join() for w in wts]
OR.UNDELIVERED_KEEP = old_keep
with open(OR.UNDELIVERED_FILE, encoding="utf-8") as f:
    rows = [l for l in f if l.strip()]
valid = 0
for r in rows:
    try:
        json.loads(r)
        valid += 1
    except Exception:
        pass
check("存档行全部完整可解析", valid == len(rows) and rows,
      f"{valid}/{len(rows)} 行")
check("压缩后不超过保留上限", len(rows) <= old_keep, f"{len(rows)} 行")

print("== 无 notify：仍走一次性返回 ==")
plain = OR._exec_shell("printf 'plain\\n'", {})
check("无 notify 返回完整文本", "plain" in plain, repr(plain))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
