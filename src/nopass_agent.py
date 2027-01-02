#!/usr/bin/env python3
"""执行层：调模型、跑 shell、读写本地状态。

这里只有原子能力，不含任何"什么时候该说什么"的判断——
命令路由与会话组装在 orchestrator，渠道报文在各自 adapter。

  chat(history, cfg, mock)        调模型，原生 Function calling，返回 assistant 消息 dict
  _sys_shell(cmd, ctx)            以服务身份跑 shell，超时/截断/stdin 关闭
  _run_cmd(cmd, timeout)          跑一条命令并拿回 CompletedProcess（给 /update 用）
  _load_home()                    读推送主渠道
  build_system_prompt(...)        拼 system prompt

本文件同时保留一个终端 REPL（python3 nopass_agent.py），
它只是众多接入渠道里的一个本地渠道，路由仍走编排层。

用法：
  python3 nopass_agent.py --profile <profile>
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

import logx
from config import load_profile_config, profile_allows_shell
from tool_registry import BUILTIN_TOOLS as TOOLS, default_registry

CHAT_SYSTEM_PROMPT = "你是一个自然、友好、简洁的通用聊天助手。\n"

# 仅在当前 profile 确实开了对应能力时才追加的提示，避免普通用户被模型提示
# 自己去用不存在的工具或 /sys 通道。
TOOLS_PROMPT = "需要观察服务器或提议运维动作时，调用提供的工具，不要输出斜杠命令文本。\n"
SHELL_PROMPT = "当前用户可使用 /sys <命令> 执行 shell，以及 /sethome、/update、/status 运维命令。\n"


SYS_TIMEOUT = 300
SYS_MAX_OUTPUT = 4096
SYS_CWD = "/opt/nopass-agent"
STREAM_SLICE = 512     # 单行无换行时，攒到这么多字符就先切一段交出去

# 隔离探测：账号权限 + 网络权限两层硬约束，不限制命令本身。
# RuntimeMaxSec 是服务端粗拍上限（先 60s），到点 systemd 收掉单元；
# SANDBOX_MAX_OUTPUT 只用于回喂模型的截断，不是 IM 侧限制。
SANDBOX_TIMEOUT = 60
SANDBOX_MAX_OUTPUT = 4096
SANDBOX_MAX_READ_BYTES = 16384   # 读端硬上限，防止父进程被大输出 OOM
SANDBOX_CWD = "/tmp"             # PrivateTmp 下为私有 tmpfs；不能落在 InaccessiblePaths 里
INACCESSIBLE_PATHS = (
    # 只封配置与状态数据；/opt/nopass-agent 是开源代码与插件，需对 probe
    # 只读可见以便执行 skill/插件脚本，写保护由 ProtectSystem=strict 兜底。
    "/etc/nopass-agent",
    "/var/lib/nopass-agent",
)
SANDBOX_UNIT_PREFIX = "nopass-sandbox"

HOME_FILE = "/var/lib/nopass-agent/home.json"

CHANNEL_KEYS = {
    "飞书": "feishu",
    "企业微信": "wecom",
    "钉钉": "dingtalk",
    "微信服务号": "wechat-service",
}


def configured_tools(cfg):
    """返回当前 profile 可用的工具声明。

    AGENT_TOOLS决定开放哪些内置工具（probe/propose/memory）；管理员安装的插件工具
    由插件运行态统一启用，不受AGENT_TOOLS限制。
    """
    registry = default_registry()
    names = registry.parse_names((cfg or {}).get("AGENT_TOOLS"))
    specs = registry.specs(names) if names else []
    seen = {(spec.get("function") or {}).get("name") for spec in specs}
    try:
        from plugin_runtime import loaded_tool_specs
        plugin_specs = loaded_tool_specs(cfg)
    except Exception:
        plugin_specs = []
    for spec in plugin_specs:
        name = (spec.get("function") or {}).get("name")
        if name and name not in seen:
            specs.append(spec)
            seen.add(name)
    return specs


def build_system_prompt(agent_name=None, channel=None, sender=None,
                        has_tools=False, has_shell=False, max_tool_rounds=None,
                        skills_prompt=None):
    """构造 system prompt：基础人设 + 按当前 profile 能力追加的段落 + 运行时上下文。

    分段自动生成：只有配置了工具的 profile 才出现工具段，只有
    AGENT_ALLOW_SHELL=true 的 profile 才出现 /sys 通道段。
    max_tool_rounds 由编排层传入，轮次说明随 MAX_TOOL_ROUNDS 单一来源变化。
    skills_prompt 由技能索引生成，只包含技能元数据索引，不含SKILL.md正文。
    """
    parts = [CHAT_SYSTEM_PROMPT.strip()]
    if has_tools:
        parts.append(TOOLS_PROMPT.strip())
        if max_tool_rounds:
            parts.append(
                f"每次回复最多{max_tool_rounds}轮：前{max_tool_rounds - 1}轮可调用工具，"
                "最后1轮只能总结；请省着用，优先合并命令。"
            )
    if skills_prompt:
        parts.append(str(skills_prompt).strip())
    if has_shell:
        parts.append(SHELL_PROMPT.strip())
    if agent_name:
        parts.append(f"你的名字是「{agent_name}」。")
    if channel:
        parts.append(f"你当前通过{channel}与用户对话。")
    if sender:
        parts.append(f"对方标识：{sender}。")
    return "\n".join(p for p in parts if p) + "\n"


def _sys_shell(cmd, ctx):
    """以服务运行身份执行 shell，超时/截断/stdin 关闭三道护栏。"""
    env = dict(os.environ)
    # 会话上下文注入：/sys 里执行的脚本可据此知道"当前是哪个渠道、哪个会话"
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    env["NOPASS_CHANNEL"] = channel_key
    env["NOPASS_CHAT_ID"] = ctx.get("chat_id", "")
    env[logx.TRACE_ENV] = logx.ensure_trace_id(ctx.get("trace_id"))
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
    env[logx.TRACE_ENV] = logx.ensure_trace_id(ctx.get("trace_id"))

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
            logx.log_event("error", stage="exec_layer_stream_read", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                           message=f"[执行层] 读取输出异常：{exc}")
        finally:
            tail = assembler.flush()
            if tail.strip():
                sink(tail)
            try:
                proc.stdout.close()
            except Exception:
                pass

    worker = logx.spawn(reader, name="nopass-stream-reader")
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


def _kill_sandbox_proc(proc, unit):
    """按进程组与单元名一起收，避免只杀 sudo 留下 transient service 继续跑。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        subprocess.run(
            ["sudo", "systemctl", "kill", "--kill-who=all", unit],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=10,
        )
    except Exception:
        pass


def _sandbox_shell(argv, ctx):
    """在独立 systemd 临时单元里跑一条模型工具调用命令。

    不限制命令本身，靠两层内核级权限兜底：
      账号权限：DynamicUser=yes（跑完即销、不留静态账号）、PrivateTmp=yes、
                PrivateIPC=yes（私有 /dev/shm）、NoNewPrivileges=yes（禁提权）、
                ProtectSystem=strict（根目录整体只读）、InaccessiblePaths 封掉
                配置与状态目录（/etc/nopass-agent、/var/lib/nopass-agent），
                /opt/nopass-agent 只读可见以便执行插件/skill 脚本；无读写豁免。
      网络权限：PrivateNetwork=yes（独立 netns，只留私有 loopback，
                不请求自定义外部接口，IMDS 与宿主本机服务均不可达）。
      RuntimeMaxSec：单元自身到点被 systemd 收掉，不依赖外层 sudo 被杀。
    读端按字节增量读，读满 SANDBOX_MAX_READ_BYTES 即停读并收单元，
    不用 capture_output 全量入内存；命令以 argv 直交 `systemd-run --`。
    临时单元由本体经免密 sudo 起系统级 transient service；执行失败如实返回，
    不降级成服务身份直跑。
    """
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    setenv = [
        "PATH=/usr/bin:/bin",
        f"NOPASS_CHANNEL={channel_key}",
        f"NOPASS_CHAT_ID={ctx.get('chat_id', '')}",
        f"{logx.TRACE_ENV}={logx.ensure_trace_id(ctx.get('trace_id'))}",
    ]

    properties = [
        "DynamicUser=yes",
        "PrivateTmp=yes",
        "PrivateIPC=yes",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateDevices=yes",
        "PrivateNetwork=yes",
        f"RuntimeMaxSec={SANDBOX_TIMEOUT}",
    ] + [f"InaccessiblePaths=-{p}" for p in INACCESSIBLE_PATHS]

    unit = f"{SANDBOX_UNIT_PREFIX}-{os.getpid()}-{time.time_ns() % 100000}"
    launch = (
        ["sudo", "systemd-run", "--unit", unit, "--pipe", "--wait", "--quiet"]
        + [v for p in properties for v in ("-p", p)]
        + ["--working-directory", SANDBOX_CWD]
        + [v for e in setenv for v in ("--setenv", e)]
        + ["--"] + argv
    )
    try:
        proc = subprocess.Popen(
            launch,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:
        return f"受控探测启动失败：{exc}"

    buf = bytearray()
    truncated = False

    def reader():
        nonlocal truncated
        try:
            while True:
                chunk = proc.stdout.read1(4096)
                if not chunk:
                    break
                room = SANDBOX_MAX_READ_BYTES - len(buf)
                if len(chunk) > room:
                    buf.extend(chunk[:room])
                    truncated = True
                    _kill_sandbox_proc(proc, unit)
                    break
                buf.extend(chunk)
        except Exception as exc:
            logx.log_event("error", stage="exec_layer_probe_read", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                           message=f"[执行层] 读取探测输出异常：{exc}")
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    worker = logx.spawn(reader, name="nopass-probe-reader")
    worker.start()
    try:
        # 仅作 sudo/systemd-run 异常卡死的兜底，业务上限由 RuntimeMaxSec 控制
        proc.wait(timeout=SANDBOX_TIMEOUT + 15)
    except subprocess.TimeoutExpired:
        _kill_sandbox_proc(proc, unit)
        proc.wait()
        return f"受控探测超时（>{SANDBOX_TIMEOUT}s），已终止。"
    worker.join(timeout=5)

    out = buf.decode("utf-8", "replace").strip() or "(无输出)"
    if len(out) > SANDBOX_MAX_OUTPUT:
        out = out[:SANDBOX_MAX_OUTPUT] + f"\n…（输出超过 {SANDBOX_MAX_OUTPUT} 字符，已截断）"
    if truncated:
        out += f"\n…（输出超过 {SANDBOX_MAX_READ_BYTES} 字节上限，已终止单元）"
    if proc.returncode != 0:
        out += f"\n[exit={proc.returncode}]"
    return out


def _load_home():
    try:
        with open(HOME_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


# ---------------- 模型调用 ----------------

# 当前只读前 2 个备选（连同主模型共 3 个候选），后续按需放开
AI_FALLBACKS_MAX = 2


def _fallback_entries(cfg):
    """解析 AI_FALLBACKS（JSON 数组）；非法配置只告警并忽略，不影响主模型。"""
    raw = str(cfg.get("AI_FALLBACKS") or "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        logx.log_event("llm_config", component="fallbacks", result="invalid", reason="invalid_json", level="warning",
                       message="[模型] AI_FALLBACKS 不是合法 JSON，已忽略备选模型")
        return []
    if not isinstance(items, list):
        logx.log_event("llm_config", component="fallbacks", result="invalid", reason="not_array", level="warning",
                       message="[模型] AI_FALLBACKS 应为 JSON 数组，已忽略备选模型")
        return []
    return items[:AI_FALLBACKS_MAX]


def _targets(cfg):
    """候选模型链：主模型 -> AI_FALLBACKS 里的备选（按数组顺序）。

    每项 {"base_url","model","api_key"}：缺 base_url 继承主模型（同供应商换模型绕配额）；
    base_url 与主模型不同时必须显式给 api_key，否则跳过，避免把主 key 发给别家。
    """
    base = str(cfg.get("AI_BASE_URL") or "").rstrip("/")
    key = str(cfg.get("AI_API_KEY") or "")
    model = str(cfg.get("AI_MODEL") or "")
    chain = [(base, model, key)]
    for item in _fallback_entries(cfg):
        if not isinstance(item, dict):
            logx.log_event("llm_config", component="fallbacks", result="invalid", reason="item_not_object", level="warning",
                           message="[模型] AI_FALLBACKS 存在非对象项，已跳过")
            continue
        bmodel = str(item.get("model") or "").strip()
        if not bmodel:
            continue
        bbase = str(item.get("base_url") or "").strip().rstrip("/") or base
        bkey = str(item.get("api_key") or "").strip()
        if not bkey:
            if bbase != base:
                logx.log_event(
                    "llm_config", component="fallbacks", result="invalid", reason="missing_api_key", level="warning",
                    message="[模型] AI_FALLBACKS 某项 base_url 与主模型不同但缺少 api_key，已跳过")
                continue
            bkey = key
        chain.append((bbase, bmodel, bkey))
    return chain


def _call_llm_impl(base, key, model, history, cfg, tools=None):
    """单次调用。返回 (ok, assistant 消息 dict 或错误文本, 是否限流)。"""
    payload = {
        "model": model,
        "messages": history,
        "max_tokens": 1024,
        "temperature": 0.6,
    }
    if tools is not None:
        payload["tools"] = tools
        payload["parallel_tool_calls"] = False
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", **logx.header()}
    timeout = int(cfg.get("AI_TIMEOUT", "25"))
    resp = requests.post(
        base + "/chat/completions", headers=headers, json=payload, timeout=timeout,
    )
    data = resp.json()
    # 兼容端点不认 parallel_tool_calls 时单独去掉该字段，保留工具能力
    if resp.status_code == 400 and "parallel_tool_calls" in str(data).lower():
        payload.pop("parallel_tool_calls", None)
        resp = requests.post(
            base + "/chat/completions", headers=headers, json=payload, timeout=timeout,
        )
        data = resp.json()
    # 少量兼容端点不认 tools：显式降级为无工具，并打日志，不静默吞掉工具能力
    if resp.status_code == 400 and tools is not None and "tool" in str(data).lower():
        logx.log_event("llm_config", component="function_calling", result="unsupported", reason="function_calling_unsupported", model=model, level="warning",
                       message=f"[执行层] {model} 不支持 Function calling，降级为无工具调用")
        payload.pop("tools", None)
        payload.pop("parallel_tool_calls", None)
        resp = requests.post(
            base + "/chat/completions", headers=headers, json=payload, timeout=timeout,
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
    message = (data["choices"][0].get("message") or {})
    # 有 tool_calls 时 content 允许为空，不能按空内容判失败
    if not message.get("content") and not message.get("tool_calls"):
        return False, "返回空内容", False
    return True, message, False


def _call_llm(base, key, model, history, cfg, tools=None):
    """模型 HTTP 调用入口：保留原有返回值，统一记录 llm_http。"""
    started = time.time()
    try:
        result = _call_llm_impl(base, key, model, history, cfg, tools=tools)
    except Exception as exc:
        logx.log_event(
            "llm_http", model=model, phase="request", status="error",
            has_tools=bool(tools),
            elapsed_ms=int((time.time() - started) * 1000),
            error_type=logx.error_type(exc), error=logx.safe_error(exc),
        )
        raise
    ok, out, limited = result
    if ok:
        logx.log_event(
            "llm_http", model=model, phase="request", status="ok",
            has_tools=bool(tools),
            elapsed_ms=int((time.time() - started) * 1000),
            error_type="", error="",
        )
    else:
        logx.log_event(
            "llm_http", model=model, phase="request",
            status="rate_limited" if limited else "error",
            has_tools=bool(tools),
            elapsed_ms=int((time.time() - started) * 1000),
            error_type="RateLimited" if limited else "LLMError",
            error=logx.safe_text(out),
        )
    return result


def chat(history, cfg, mock, allow_tools=True):
    """调模型，返回 OpenAI assistant 消息 dict（含 content 与可选 tool_calls）。"""
    if mock:
        last = history[-1]
        prefix = "（mock 工具结果已收到）" if last.get("role") == "tool" else "（mock 回声）我收到了你的消息："
        return {"role": "assistant", "content": prefix + str(last.get("content", ""))}

    chain = _targets(cfg)
    if not all(chain[0]):
        return {"role": "assistant",
                "content": "未配置 AI_BASE_URL / AI_API_KEY / AI_MODEL，请用 --mock 运行，或在 .env 配好。"}

    tools = configured_tools(cfg) if allow_tools else None
    if not tools:
        tools = None
    quota_msg = ""
    last_err = ""
    for idx, (base, model, key) in enumerate(chain):
        try:
            ok, out, limited = _call_llm(base, key, model, history, cfg, tools=tools)
            # 限流：短退避重试一次
            if not ok and limited:
                time.sleep(int(cfg.get("AI_RETRY_DELAY", "3")))
                ok, out, limited = _call_llm(base, key, model, history, cfg, tools=tools)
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
                if idx < len(chain) - 1:
                    continue
                return {"role": "assistant", "content": quota_msg}
            last_err = f"{model}：{out}"
            if idx < len(chain) - 1:
                continue
        except Exception as exc:
            last_err = f"{model}：{exc}"
            if idx < len(chain) - 1:
                continue
    return {"role": "assistant", "content": f"LLM 调用失败：{last_err or quota_msg}"}


# ---------------- 本地渠道（终端 REPL）----------------

def _local_profile(argv):
    """本机 REPL 的 profile：--profile <名> 优先，其次 NOPASS_PROFILE。"""
    env_profile = (os.getenv("NOPASS_PROFILE") or "").strip()
    for i, arg in enumerate(argv):
        if arg == "--profile":
            return (argv[i + 1].strip() if i + 1 < len(argv) else "")
        if arg.startswith("--profile="):
            return arg.split("=", 1)[1].strip()
    return env_profile


def main():
    # 延迟导入：编排层依赖本模块的执行原语，顶层互导会成环。
    from orchestrator import respond, texts

    logx.setup()
    if not logx.current_trace_id():
        logx.bind_trace(logx.new_trace_id())
    mock = "--mock" in sys.argv
    profile = _local_profile(sys.argv)
    if not profile:
        print("本机 REPL 需要显式指定 profile：--profile <名> 或 NOPASS_PROFILE=<名>。")
        return 2
    cfg = load_profile_config(profile)
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        print(f"[插件] 初始化失败：{exc}", flush=True)
    # 权限只按当前 profile 的 AGENT_ALLOW_SHELL，本机 REPL 不额外提权
    ctx = {
        "cfg": cfg, "mock": mock, "allow_shell": profile_allows_shell(cfg),
        "trace_id": logx.current_trace_id(),
        # 长命令进度直接印在终端，与 IM 渠道走同一个上报口径
        "notify": lambda line: print("bot> " + line, flush=True),
    }

    print("个人 Agent 已启动。/sys <shell 命令> 走带外通道；输入 quit 退出。")
    if mock:
        print("[mock 模式] 仅聊天用本地回声，权限仍按当前 profile。")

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

        trace_id = logx.new_trace_id()
        logx.bind_trace(trace_id)
        ctx["trace_id"] = trace_id
        print("bot> " + texts(respond(text, ctx)))


if __name__ == "__main__":
    sys.exit(main() or 0)
