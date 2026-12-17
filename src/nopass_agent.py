#!/usr/bin/env python3
"""执行层：调模型、跑 shell、读写本地状态。

这里只有原子能力，不含任何"什么时候该说什么"的判断——
命令路由与会话组装在 orchestrator，渠道报文在各自 adapter。

  chat(history, cfg, mock)        调模型，零工具零执行能力
  _sys_shell(cmd, ctx)            以服务身份跑 shell，超时/截断/stdin 关闭
  _run_cmd(cmd, timeout)          跑一条命令并拿回 CompletedProcess（给 /update 用）
  _load_home()                    读推送主渠道
  build_system_prompt(...)        拼 system prompt

本文件同时保留一个终端 REPL（python3 nopass_agent.py），
它只是众多接入渠道里的一个本地渠道，路由仍走编排层。

用法：
  python3 nopass_agent.py --mock
  printf '你好\n/sys df -h\n' | python3 nopass_agent.py --mock
"""
import codecs
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

import requests

from config import load_config

CHAT_SYSTEM_PROMPT = (
    "你是一个自然、友好、简洁的通用聊天助手。\n"
    "你有两个带外命令通道：\n"
    "- /sys <任意 shell 命令>   以服务器身份执行，供授权运维使用，"
    "如 /sys df -h、/sys systemctl status nopass-agent\n"
    "- /probe <只读观察命令>   在隔离身份下执行，只允许查看状态、日志、进程、"
    "端口等只读信息，不允许写盘、装软件或改配置；如 /probe ps aux、/probe free -m\n"
    "- /sethome       把当前会话设为推送/运维主渠道\n"
    "- /update        从 GitHub 拉最新代码，重打包 deb 并安装\n"
    "- /status        查看服务运行状态\n"
)

SYS_TIMEOUT = 300
SYS_MAX_OUTPUT = 4096
SYS_CWD = "/opt/nopass-agent"
STREAM_SLICE = 512     # 单行无换行时，攒到这么多字符就先切一段交出去

# 受控探测：在独立的 systemd 临时单元里跑，动态用户、私有 tmpfs、禁提权，
# 持久化目录只读。探测只做只读观察，不落地任何产物。
SANDBOX_TIMEOUT = 60
SANDBOX_MAX_OUTPUT = 4096
SANDBOX_READ_ONLY_PATHS = (
    "/opt/nopass-agent",
    "/etc/nopass-agent",
    "/var/lib/nopass-agent",
)
SANDBOX_UNIT_PREFIX = "nopass-sandbox"

HOME_FILE = "/var/lib/nopass-agent/home.json"

CHANNEL_KEYS = {
    "飞书": "feishu",
    "企业微信": "wecom",
    "钉钉": "dingtalk",
}


def build_system_prompt(agent_name=None, channel=None, sender=None):
    """构造 system prompt：基础人设 + 运行时上下文。

    agent_name / channel / sender 都由接入层（adapter）传入，代码里不写死；
    哪个为空就不加哪句，避免引入不存在的身份信息。
    """
    parts = [CHAT_SYSTEM_PROMPT]
    if agent_name:
        parts.append(f"你的名字是「{agent_name}」。")
    if channel:
        parts.append(f"你当前通过{channel}与用户对话。")
    if sender:
        parts.append(f"对方标识：{sender}。")
    return "".join(parts)


def _sys_shell(cmd, ctx):
    """以服务运行身份执行 shell，超时/截断/stdin 关闭三道护栏。"""
    env = dict(os.environ)
    # 会话上下文注入：/sys 里执行的脚本可据此知道"当前是哪个渠道、哪个会话"
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    env["NOPASS_CHANNEL"] = channel_key
    env["NOPASS_CHAT_ID"] = ctx.get("chat_id", "")
    try:
        r = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=SYS_TIMEOUT,
            stdin=subprocess.DEVNULL,
            cwd=SYS_CWD,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return f"命令超时（>{SYS_TIMEOUT}s），已终止。"
    out = r.stdout
    if r.stderr:
        out += "\n[stderr]\n" + r.stderr
    out = out.strip() or "(无输出)"
    if len(out) > SYS_MAX_OUTPUT:
        out = out[:SYS_MAX_OUTPUT] + f"\n…（输出超过 {SYS_MAX_OUTPUT} 字符，已截断）"
    if r.returncode != 0:
        out += f"\n[exit={r.returncode}]"
    return out


# 终端控制序列：CSI（颜色、光标移动、清行）与 OSC（超链接、设标题）。
# OSC 以 ESC ] 开头，由 BEL 或 ESC \ 结束，内容不能出现在纯文本渠道里。
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC ... BEL / ST
    r"|\x1b\[[0-9;?]*[ -/]*[@-~]"             # CSI
    r"|\x1b[()][A-Za-z0-9]"                   # 字符集切换 ESC ( B
)


class _StreamText:
    """把子进程原始输出整理成纯文本：剥控制序列、回车刷行只留末段。

    回车（\\r）在终端里是把光标移回行首覆盖重写，进度条就靠它原地刷新。
    纯文本渠道没有覆盖能力，所以只保留最后一次刷到的内容，丢弃被覆盖的旧段。
    不完整的行留在内部缓冲，等换行或收尾时再交出去。

    但长日志常常一行几 KB 甚至不带换行，全扣在行缓冲里就等于不流式了。
    因此提供 soft_limit：单行攒到这个长度就先切一段交出去（段间不加换行，
    上层直接拼接仍是原文），保证无换行输出也能边产边推。
    """

    def __init__(self):
        self._line = ""

    def feed(self, raw, soft_limit=0):
        """吃一段原始文本，返回已经可以立即发出去的可见文本。

        返回内容原样拼接即为输入（除控制序列与回车覆盖部分），不做任何
        strip——批与批之间剥掉行尾换行会把相邻两行粘成一行。
        """
        parts = []
        for ch in _ANSI_RE.sub("", raw):
            if ch == "\r":
                self._line = ""
            elif ch == "\n":
                parts.append(self._line + "\n")
                self._line = ""
            elif ch in ("\x07", "\x08"):
                continue
            else:
                self._line += ch
                if soft_limit and len(self._line) >= soft_limit:
                    parts.append(self._line)
                    self._line = ""
        return "".join(parts)

    def flush(self):
        """收尾：把没有换行结尾的最后一段取出来。"""
        line, self._line = self._line, ""
        return line


def _sys_shell_stream(cmd, ctx, sink):
    """流式执行 /sys 命令，边跑边把可见文本交给 sink；返回收尾状态文本。

    与 _sys_shell 同一套护栏（服务身份、SYS_CWD、关闭 stdin、SYS_TIMEOUT），
    区别只有两点：输出边产边取；stderr 合进 stdout，顺序按真实产出时间排，
    与终端里看到的顺序一致。

    返回空串表示正常退出、无需额外提示；否则返回超时或退出码一行提示。
    """
    env = dict(os.environ)
    # 会话上下文注入：/sys 里执行的脚本可据此知道"当前是哪个渠道、哪个会话"
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    env["NOPASS_CHANNEL"] = channel_key
    env["NOPASS_CHAT_ID"] = ctx.get("chat_id", "")

    try:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=SYS_CWD,
            env=env,
            start_new_session=True,   # 自成进程组，超时能连子进程一起收
        )
    except Exception as exc:
        return f"启动失败：{exc}"

    assembler = _StreamText()
    # 按块解码：多字节字符可能被管道切断，交给增量解码器拼回来
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def reader():
        try:
            while True:
                # read1 只做一次底层读，有数据就返回，不等攒满缓冲区
                raw = proc.stdout.read1(65536)
                if not raw:
                    break
                text = assembler.feed(decoder.decode(raw), STREAM_SLICE)
                if text:
                    sink(text)
            rest = decoder.decode(b"", True)
            if rest:
                text = assembler.feed(rest, STREAM_SLICE)
                if text:
                    sink(text)
        except Exception as exc:
            print(f"[执行层] 读取输出异常：{exc}", flush=True)
        finally:
            tail = assembler.flush()
            if tail.strip():
                sink(tail)
            try:
                proc.stdout.close()
            except Exception:
                pass

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()

    timed_out = False
    try:
        proc.wait(timeout=SYS_TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
        # 只杀 shell 会留下后台子进程攥着管道，读线程就一直等不到 EOF。
        # 命令跑在独立进程组里，整组一起收，才谈得上"到点终止"。
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        proc.wait()
    worker.join(timeout=5)

    if timed_out:
        return f"命令超时（>{SYS_TIMEOUT}s），已终止。"
    if proc.returncode:
        return f"[exit={proc.returncode}]"
    return ""


def _run_cmd(cmd, timeout=300):
    return subprocess.run(
        cmd, shell=True, capture_output=True, text=True,
        timeout=timeout, stdin=subprocess.DEVNULL, cwd=SYS_CWD,
    )


def _sandbox_shell(cmd, ctx):
    """在独立 systemd 临时单元里跑一条受控探测命令。

    与 /sys 带外通道的区别：/sys 以服务身份（ubuntu）直接执行，留给授权人；
    这里走 systemd 动态用户，跑完即回收，且：
      - DynamicUser=yes：用完即销，不留静态账号
      - PrivateTmp=yes：只在私有 tmpfs 里写，不落持久化目录
      - NoNewPrivileges=yes：禁止提权
      - 持久化目录以只读挂载：读配置/日志/状态放开，写不进去
      - 网络不隔离：留宿主 netns，外联由模型端点侧控制
    临时单元由本体经免密 sudo 起系统级 transient service；命令只做只读观察。
    执行失败（无 sudo、systemd 不可用、启动超时等）如实返回错误文本，不降级成
    服务身份直跑。
    """
    # 不继承服务环境：避免把 AI key 等敏感变量带进隔离进程，只注入最小 PATH 与会话上下文。
    env = {"PATH": "/usr/bin:/bin"}
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    env["NOPASS_CHANNEL"] = channel_key
    env["NOPASS_CHAT_ID"] = ctx.get("chat_id", "")

    properties = [
        "DynamicUser=yes",
        "PrivateTmp=yes",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateDevices=yes",
    ]
    # strict 模式下整棵根目录只读；把需要读的配置/状态目录从保护里豁免出来，
    # 仍以只读形式挂回，读放开、写不进去。
    for path in SANDBOX_READ_ONLY_PATHS:
        properties.append(f"ReadOnlyPaths={path}")

    unit = f"{SANDBOX_UNIT_PREFIX}-{os.getpid()}-{time.time_ns() % 100000}"
    props = " ".join(f"-p {p}" for p in properties)
    # 命令经 /bin/sh -c 进临时单元；stdin 关闭，环境只注入会话上下文。
    shell_cmd = "/bin/sh -c " + _quote(cmd)
    launch = (
        f"sudo systemd-run --unit={unit} --pipe --wait --quiet {props} "
        f"--working-directory={SYS_CWD} {shell_cmd}"
    )
    try:
        r = subprocess.run(
            launch,
            shell=True,
            capture_output=True,
            text=True,
            timeout=SANDBOX_TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return f"受控探测超时（>{SANDBOX_TIMEOUT}s），已终止。"
    except Exception as exc:
        return f"受控探测启动失败：{exc}"

    out = r.stdout
    if r.stderr:
        out += "\n[stderr]\n" + r.stderr
    out = out.strip() or "(无输出)"
    if len(out) > SANDBOX_MAX_OUTPUT:
        out = out[:SANDBOX_MAX_OUTPUT] + f"\n…（输出超过 {SANDBOX_MAX_OUTPUT} 字符，已截断）"
    if r.returncode != 0:
        out += f"\n[exit={r.returncode}]"
    return out


def _quote(cmd):
    """把 shell 命令包成 systemd-run 实参里的单引号字符串。"""
    return "'" + cmd.replace("'", "'\"'\"'") + "'"


def _load_home():
    try:
        with open(HOME_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


# ---------------- 模型调用 ----------------

def _targets(cfg):
    """候选模型链：主模型 -> 备选 -> 兜底。

    同级备选（如同一 key 下换模型）能绕开按模型分桶的配额；
    跨供应商兜底用于整家不可用的情况。任一环节未配置则跳过。
    """
    base = cfg.get("AI_BASE_URL", "").rstrip("/")
    key = cfg.get("AI_API_KEY", "")
    model = cfg.get("AI_MODEL", "")
    chain = [(base, model, key)]
    for suffix in ("", "2"):
        bmodel = cfg.get(f"AI_BACKUP{suffix}_MODEL", "")
        if bmodel:
            chain.append((
                (cfg.get(f"AI_BACKUP{suffix}_BASE_URL", "") or base).rstrip("/"),
                bmodel,
                cfg.get(f"AI_BACKUP{suffix}_API_KEY", "") or key,
            ))
    return chain


def _call_llm(base, key, model, history, cfg):
    """单次调用。返回 (ok: bool, 内容或错误信息, 是否限流)。"""
    payload = {
        "model": model,
        "messages": history,
        "max_tokens": 512,
        "temperature": 0.6,
        # 关键：没有 tools 字段。LLM 无工具、无执行能力。
    }
    resp = requests.post(
        base + "/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=int(cfg.get("AI_TIMEOUT", "25")),
    )
    data = resp.json()
    # Gemini 等供应商报错时返回 JSON 数组 [{ "error": {...} }]，
    # 不是 OpenAI 的 { "choices": [...] }，必须先判形态，否则真原因会被解析错误盖掉。
    if isinstance(data, list):
        err = (data[0] or {}).get("error", {}) if data else {}
        msg = str(err.get("message", ""))
        if err.get("code") == 429 or "RESOURCE_EXHAUSTED" in str(err.get("status", "")):
            return False, msg, True
        return False, f"HTTP {resp.status_code} {err.get('status', '')} {msg[:200]}".strip(), False
    if not isinstance(data, dict) or "choices" not in data:
        return False, f"HTTP {resp.status_code} 响应异常：{str(data)[:200]}", False
    content = (data["choices"][0].get("message") or {}).get("content")
    if not content:
        return False, "返回空内容", False
    return True, content.strip(), False


def chat(history, cfg, mock):
    if mock:
        return "（mock 回声）我收到了你的消息：" + history[-1]["content"]

    chain = _targets(cfg)
    if not all(chain[0]):
        return "未配置 AI_BASE_URL / AI_API_KEY / AI_MODEL，请用 --mock 运行，或在 .env 配好。"

    quota_msg = ""
    last_err = ""
    for idx, (base, model, key) in enumerate(chain):
        try:
            ok, out, limited = _call_llm(base, key, model, history, cfg)
            # 限流：短退避重试一次
            if not ok and limited:
                time.sleep(int(cfg.get("AI_RETRY_DELAY", "3")))
                ok, out, limited = _call_llm(base, key, model, history, cfg)
            if ok:
                return out
            if limited:
                m = re.search(r"retry in ([\d.]+)s", out)
                detail = re.search(r"limit: (\d+)", out)
                scope = "每分钟" if "per minute" in out else ("每天" if "per day" in out else "")
                note = f"（免费档{scope}限 {detail.group(1)} 次）" if (detail and scope) else ""
                quota_msg = (f"当前模型额度已达上限{note}，"
                             f"请约 {int(float(m.group(1)))} 秒后再试。" if m else
                             f"当前模型额度已达上限{note}，请稍后再试。")
                # 有备选就继续降级
                if idx < len(chain) - 1:
                    continue
                return quota_msg
            last_err = f"{model}：{out}"
            if idx < len(chain) - 1:
                continue
        except Exception as exc:
            last_err = f"{model}：{exc}"
            if idx < len(chain) - 1:
                continue
    return f"LLM 调用失败：{last_err or quota_msg}"


# ---------------- 本地渠道（终端 REPL）----------------

def main():
    # 延迟导入：编排层依赖本模块的执行原语，顶层互导会成环。
    from orchestrator import respond, texts

    mock = "--mock" in sys.argv
    cfg = load_config()
    # 本机交互模式：终端里的人就是服务器本人，/sys 免白名单
    ctx = {
        "cfg": cfg, "mock": mock, "allow_shell": True, "local_trust": True,
        # 长命令进度直接印在终端，与 IM 渠道走同一个上报口径
        "notify": lambda line: print("bot> " + line, flush=True),
    }

    print("个人 Agent 已启动。/sys <shell 命令> 走带外通道；输入 quit 退出。")
    if mock:
        print("[mock 模式] 聊天用本地回声，/sys 为真实执行。")

    interactive = sys.stdin.isatty()
    while True:
        try:
            line = input("you> " if interactive else "")
        except EOFError:
            break
        text = (line or "").strip()
        if not text:
            continue
        if text.lower() in ("quit", "exit", "q"):
            print("已退出。")
            break

        print("bot> " + texts(respond(text, ctx)))


if __name__ == "__main__":
    main()
