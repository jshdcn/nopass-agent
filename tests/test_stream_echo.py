"""流式回显的离线回归：文本清理、三条推送触发条件、串行去重。

本机有 sh 与 coreutils，直接跑真实短命令；SYS_CWD 改到临时目录，
避免依赖 /opt/nopass-agent。
"""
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

if "config" not in sys.modules:
    _cfg = types.ModuleType("config")
    _cfg.load_config = lambda: {}
    sys.modules["config"] = _cfg

import nopass_agent as NA
import orchestrator as OR

# 命令在临时目录里跑，不依赖部署路径
NA.SYS_CWD = tempfile.mkdtemp(prefix="nopass-stream-")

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
check("累计回显不超过上限", joined3.count("x") <= NA.SYS_MAX_OUTPUT, f"{joined3.count('x')} 字符")
check("超限时给出截断提示", "已截断" in joined3, repr(joined3[-40:]))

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

print("== 无 notify：仍走一次性返回 ==")
plain = OR._exec_shell("printf 'plain\\n'", {})
check("无 notify 返回完整文本", "plain" in plain, repr(plain))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
