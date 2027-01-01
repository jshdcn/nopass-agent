#!/usr/bin/env python3
"""编排层：决定说什么。

三种模式各归一处：
  被动回复  respond(content, ctx)             命令优先，其次扩展，最后模型
  按钮确认  on_choice(ctx, id, accept=True)   只认本层登记过的待确认命令
  主动推送  push(prompt, cfg, agent_name="")  单轮，不碰会话历史

动作渠道中立，本层不认识任何渠道报文：
  {"type": "text", "text": "..."}
  {"type": "menu", "options": [{"id": "...", "label": "..."}]}
  {"type": "confirm", "id": "...", "text": "...", "yes": "接受", "no": "拒绝"}
接入层负责渲染，并把点击归一化成 {"type": "choice", "id": "..."} 送回来。

两个挂载点，都不挂时本体照常独立运行：
  存储  NOPASS_STORE=<模块名>     模块需提供 open_store()，返回对象含 append/history
                              未配置或加载失败则用进程内存（默认）
  扩展  NOPASS_EXTENSION=<模块名> 模块需提供 handle(content, ctx) -> 动作列表或 None，
                              以及可选 context(key, ctx) -> 追加进 system prompt 的文本

模型侧走原生 Function calling：
  probe(command)       在隔离临时单元执行，结果以 role="tool" 落 history 并回喂模型，
                       不推 IM、不进 undelivered.jsonl；无命令白名单。
  propose(command)     渲染确认卡片给人点确认，接受后走 match_command 执行并回显；
                       支持一条 shell 命令，或 /sethome、/update、/status。
  memory(action, ...)  按 profile 读写三张结构化长期记忆表（customer_businesses /
                       business_steps / step_risks），实现见 profile_memory.py。
接入层自报支持确认卡片才发卡片；不支持的渠道不发确认件，也不附任何命令注解。

执行原语（调模型、跑 shell、读写 home）在 nopass_agent 里，本层只管决策。
"""
import copy
import glob
import hashlib
import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

import logx
from config import load_config, profile_allows_shell
from nopass_agent import (
    CHANNEL_KEYS,
    HOME_FILE,
    build_system_prompt,
    chat,
    configured_tools,
    _load_home,
    _run_cmd,
    _sandbox_shell,
    _sys_shell,
    _sys_shell_stream,
)
from tool_registry import default_registry

COMMAND_PREFIX = "/sys"
# 与 match_command 共用一张表：/sys 带参数，其余是无参运维命令（人发 IM 入口）。
OP_COMMANDS = ("/sethome", "/update", "/status")
# 工具调用回环上限：6 轮总调用 = 前 5 轮允许工具 + 最后 1 轮关闭工具产摘要，
# 既防模型反复调 probe 刷 transient unit，也给连续排查留出余量。
MAX_TOOL_ROUNDS = 6
# 工具回执 prompt 续跑：无模型 MCP 服务只做材料校验、拼下一轮节点 prompt，
# 宿主拿到回执里的 prompt 后替它跑模型、把结果回填进 materials 再调同一工具。
# 只按 profile 的 AGENT_PROMPT_LOOP 开启，默认关——别的插件工具恰好返回 prompt
# 字段时不会被顺手触发。续跑轮数按关卡数给余量（三关 + 一次返工），与上面 6 轮
# 工具回环分开计。
PROMPT_LOOP_MAX = 4
PROMPT_LOOP_LIMIT = 6          # profile 配置的上限封顶，防一次续跑吃掉整轮预算
PROMPT_LOOP_PARSE_TRIES = 2    # 同一关模型输出解析失败时的尝试次数
PROMPT_LOOP_ARG = "materials"  # 回填参数名：回执 missing[0] 作为键写进这个对象
# 节点 prompt 是纯指令（business 关还要求“把用户自然语言描述的业务标准化”），
# 用户原话不在 prompt 里，由宿主把最近几轮对话拼在 prompt 后面。
PROMPT_LOOP_CONTEXT_TURNS = 6      # 最多带最近几条对话
PROMPT_LOOP_CONTEXT_CHARS = 4000   # 单条对话截断长度
PROMPT_LOOP_SYSTEM = (
    "你是按上游向导契约产出内容的大模型节点。严格按用户消息里的输出契约回复："
    "只输出合法 JSON，不加解释，不套代码块。"
)
HEARTBEAT_SEC = 20      # 长命令无输出时的保底回报间隔
STREAM_PUSH_CHARS = 4096  # 流式回显攒够这么多字符就触发一次推送
# 单条推送的字节上限。4096 字符按中文 UTF-8 算约 12KB，会超过钉钉（2048 字节）
# 和企微（智能机器人 2048 字节 / 群机器人 markdown 4096 字节）的单条限制，
# 所以推送前按字节再切一刀，取三端最小安全值。
STREAM_PUSH_BYTES = 2048
# 队列最多缓存的条数。满了之后读线程阻塞在这里，压力顺着管道传回命令，
# 命令只是变慢、不会被杀，已产出的内容一条不丢。
STREAM_QUEUE_MAX = 256
# 单条入队的最长等待。渠道彻底挂死时不再无限等，记一次丢弃并在收尾时明示；
# 这是自保，不是策略。
STREAM_PUT_WAIT = 60
# 未送达内容的落地文件。渠道拒收时唯一不依赖该渠道的存储：消息送不出去，
# 原文至少还在磁盘上，下一次有机会再告诉用户。
UNDELIVERED_FILE = "/var/lib/nopass-agent/undelivered.jsonl"
UNDELIVERED_KEEP = 2000     # 压缩时保留的最近条数
PUSH_RETRY = 1              # 渠道抖动时重试次数，重试成功就不用惊动用户
PUSH_RETRY_GAP = 0.5        # 重试间隔
PENDING_TTL = 600       # 待确认命令的有效期
PENDING_LIMIT = 64      # 未点掉的条数上限
# 长期记忆清除口令：不进模型，直接按当前 profile 删除三张表里的记录。
CLEAR_MEMORY_WORDS = ("清除记忆", "清除长期记忆", "清空记忆", "忘记我的记忆")

DEB_OUT = "/var/lib/nopass-agent/debs"
CORE_PKG = "python3-nopass-agent"
CONNECTOR_PKGS = (
    "python3-nopass-agent-connector-wecom",
    "python3-nopass-agent-connector-dingtalk",
    "python3-nopass-agent-connector-feishu",
    "python3-nopass-agent-connector-wechat-service",
)
DEB_PKGS = (CORE_PKG,) + CONNECTOR_PKGS
# /update 双通道，由公共 env 的 UPDATE_CHANNEL 指定（默认 release）：
# - release：从 GitHub Release 拉已构建包，主体 + 已安装连接器的 <包名>_<版本>_all.deb
#   与 SHA256SUMS 同在一份 Release 上，缺一个就不装，校验摘要后安装；
#   未安装的连接器和插件不随更新安装；
# - develop：拉 main 分支最新源码，在服务器上调用 packaging/build_debs.py 编译成 deb 后安装。
UPDATE_REPO = "jshdcn/nopass-agent"
UPDATE_GIT_URL = f"https://github.com/{UPDATE_REPO}.git"
UPDATE_BRANCH = "main"
UPDATE_DIR = "/var/lib/nopass-agent/repo"
UPDATE_CHANNELS = ("release", "develop")
RELEASE_REPO = UPDATE_REPO
RELEASE_API = f"https://api.github.com/repos/{RELEASE_REPO}/releases"
RELEASE_SUMS = "SHA256SUMS"
PLUGIN_PKG_PREFIX = "nopass-agent-plugin-"
_PLUGIN_DEB_RE = re.compile(
    r"^(nopass-agent-plugin-[a-z0-9][a-z0-9+.-]*)_"
    r"([0-9][A-Za-z0-9.+~-]*)_(all|amd64|arm64|armhf|i386)\.deb$"
)


# ---------------------------------------------------------------- 动作


def text(content):
    return {"type": "text", "text": content}


def menu(options):
    """options: [{"id": ..., "label": ...}]"""
    return {"type": "menu", "options": list(options)}


def confirm(pid, cmd):
    """待确认命令：id 只是取件凭据，命令正文留在本层，不由渠道回传。"""
    return {"type": "confirm", "id": pid, "text": cmd, "yes": "接受", "no": "拒绝"}


def texts(actions):
    """接入层的便利函数：把一批 text 动作合成一条消息。"""
    return "\n".join(a["text"] for a in actions if a.get("type") == "text")


# ---------------------------------------------------------------- 存储


class MemoryStore:
    """默认后端：进程内存，随进程结束消失。

    history() 返回副本而不是内部列表——SQLite 一类外部后端做不到「改返回值就等于
    改存储」，两个实现的行为必须一致，否则换个后端就换了语义。

    只存会话历史。报文去重、消息 ID 映射都在接入层，编排层不感知任何渠道标识。
    """

    name = "memory"

    def __init__(self, max_turns=20):
        self._dialogue = {}
        self._max_turns = max_turns

    def append(self, key, role, content, extra=None):
        msg = {"role": role, "content": content}
        if extra:
            msg.update(extra)
        turns = self._dialogue.setdefault(key, [])
        turns.append(msg)
        if len(turns) > self._max_turns * 2:
            del turns[:len(turns) - self._max_turns * 2]

    def history(self, key):
        return [dict(m) for m in self._dialogue.get(key, [])]

    def clear(self, key):
        """删除某个会话的全部历史（取消关注等需要删除用户信息时调用）。"""
        self._dialogue.pop(key, None)


_STORE = None


def store():
    """惰性打开：adapter 是先 import 后 load_dotenv，配置要等真正用到时再读。"""
    global _STORE
    if _STORE is None:
        _STORE = _open_store()
    return _STORE


def _open_store():
    name = (os.getenv("NOPASS_STORE") or "").strip()
    if not name:
        return MemoryStore()
    try:
        module = __import__(name, fromlist=["open_store"])
        impl = module.open_store()
        for method in ("append", "history"):
            if not callable(getattr(impl, method, None)):
                raise TypeError(f"缺少方法 {method}()")
        logx.log_event("orchestrator_store_mounted", message=f"[编排层] 已挂载存储：{name}")
        return impl
    except Exception as exc:
        logx.log_event("orchestrator_store_fallback", level="warning", message=f"[编排层] 存储 {name} 不可用，回退内存：{exc}")
        return MemoryStore()


# ---------------------------------------------------------------- 扩展


_EXT = False    # False = 尚未尝试加载；None = 没有扩展


def extension():
    global _EXT
    if _EXT is False:
        _EXT = None
        name = (os.getenv("NOPASS_EXTENSION") or "").strip()
        if name:
            try:
                _EXT = __import__(name, fromlist=["handle"])
                logx.log_event("orchestrator_extension_mounted", message=f"[编排层] 已挂载扩展：{name}")
            except Exception as exc:
                logx.log_event("orchestrator_extension_fallback", level="warning", message=f"[编排层] 扩展 {name} 不可用，按无扩展运行：{exc}")
    return _EXT


# ---------------------------------------------------------------- 入口


def _legacy_session_key(ctx):
    """旧会话键：profile:channel:chat_id，用于兼容存量历史和未带bot_id的调用。"""
    base = f"{ctx.get('channel') or 'local'}:{ctx.get('chat_id') or 'local'}"
    profile = (ctx.get("profile") or "").strip()
    return f"{profile}:{base}" if profile else base


def _session_key(ctx):
    """会话唯一键：channel + bot_id + corp_id + user_id。

    字段缺失显式留空，不拿别的字段冒充；未携带bot_id/corp_id的旧调用仍用旧键。
    """
    bot_id = str(ctx.get("bot_id") or "").strip()
    corp_id = str(ctx.get("corp_id") or "").strip()
    if not (bot_id or corp_id):
        return _legacy_session_key(ctx)
    channel = ctx.get("channel") or "local"
    user_id = (str(ctx.get("user_id") or "").strip()
               or str(ctx.get("sender") or "").strip()
               or str(ctx.get("chat_id") or "").strip()
               or "local")
    return f"{channel}:{bot_id}:{corp_id}:{user_id}"


def _active_session_key(ctx):
    """优先新键；存量历史还在旧键时继续读写旧键，避免升级后丢上下文。"""
    key = _session_key(ctx)
    legacy = _legacy_session_key(ctx)
    if key == legacy:
        return key
    try:
        if not store().history(key) and store().history(legacy):
            return legacy
    except Exception:
        pass
    return key


REF_MAX_CHARS = 2000    # 引用正文回灌模型的截断长度


def _compose_user_message(content, ctx):
    """把本轮用户消息与引用上下文拼成一条喂给模型的文本。

    接入层已把被引用原文归一化成 reply_text（报文内嵌或接入层自行反查得到）；
    编排层只消费这段文本，不感知消息 ID，也不做远端回捞。拿不到原文时当普通消息，
    不猜内容。
    """
    ref = (ctx.get("reply_text") or "").strip()
    if not ref:
        return content
    if len(ref) > REF_MAX_CHARS:
        ref = ref[:REF_MAX_CHARS] + "…（引用内容已截断）"
    return f"【引用消息】\n{ref}\n——\n{content}"


def _ensure_plugin_runtime():
    try:
        from plugin_runtime import ensure_plugin_runtime
        return ensure_plugin_runtime()
    except Exception as exc:
        logx.log_event("orchestrator_plugin_runtime_unavailable", level="error", message=f"[编排层] 插件运行态不可用：{exc}")
        return None


def _system_prompt(key, ctx):
    cfg = ctx.get("cfg") or {}
    runtime = _ensure_plugin_runtime()
    prompt = build_system_prompt(
        agent_name=(cfg.get("AI_NAME") or "").strip() or None,
        channel=ctx.get("channel"),
        sender=ctx.get("sender"),
        has_tools=bool(configured_tools(cfg)),
        has_shell=profile_allows_shell(cfg),
        max_tool_rounds=MAX_TOOL_ROUNDS,
        skills_prompt=runtime.skill_prompt(cfg) if runtime is not None else None,
    )
    ext = extension()
    hook = getattr(ext, "context", None) if ext is not None else None
    if callable(hook):
        try:
            extra = hook(key, ctx)
        except Exception as exc:
            logx.log_event("orchestrator_extension_context_failed", level="error", message=f"[编排层] 扩展 context() 异常：{exc}")
            extra = ""
        if extra:
            prompt = prompt + "\n\n" + str(extra)
    return prompt


def _as_message(out):
    """兼容把 chat 打成纯字符串的调用方与测试桩。"""
    return out if isinstance(out, dict) else {"role": "assistant", "content": str(out or "")}


def chat_message(history, cfg, mock, allow_tools=True):
    """走执行层原生 Function calling；测试可直接替换 chat 或本函数。"""
    return _as_message(chat(history, cfg, mock, allow_tools=allow_tools))


def _tool_call_args(call):
    fn = call.get("function") or {}
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        args = {}
    return fn.get("name") or "", (args if isinstance(args, dict) else {}), call.get("id") or ""


def _clean_history(history):
    """全局清理悬空 tool_calls 与孤儿 tool，只留标准字段，避免 provider 400。

    进程可能在 assistant(tool_calls) 与 tool 回执之间重启，留下中段悬空调用；
    只裁头部碰不到，必须在任何回灌前做全局配对。
    """
    tool_ids = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
    valid_ids = set()
    for m in history:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            if all((c.get("id") or "") in tool_ids for c in m["tool_calls"]):
                valid_ids.update(c.get("id") for c in m["tool_calls"])
    out = []
    for m in history:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            calls = m["tool_calls"]
            if not all((c.get("id") or "") in valid_ids for c in calls):
                continue
            out.append({
                "role": "assistant",
                "content": m.get("content"),
                "tool_calls": [
                    {"id": c.get("id"), "type": c.get("type") or "function",
                     "function": c.get("function")}
                    for c in calls
                ],
            })
        elif role == "tool":
            if m.get("tool_call_id") not in valid_ids:
                continue
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id"),
                        "content": m.get("content")})
        elif role in ("user", "assistant", "system"):
            out.append({"role": role, "content": m.get("content")})
    return out


def _normalize_propose(cmd):
    """把 propose 的命令规范化为带前缀的完整命令（卡片展示与 pending 登记一致）。

    与 main 的确认卡片口径一致：/sethome、/update、/status 原样，
    其余补 /sys 前缀；只有前缀没有命令内容返回空串。
    """
    c = (cmd or "").strip()
    if c.startswith(COMMAND_PREFIX + " "):
        c = c[len(COMMAND_PREFIX):].strip()
    if not c or c == COMMAND_PREFIX:
        return ""
    op = c.split(None, 1)[0].lstrip("/")
    if op in tuple(k.lstrip("/") for k in OP_COMMANDS):
        return "/" + op          # 三个动作都是无参的，多余参数丢弃
    return (COMMAND_PREFIX + " " + c).strip()


def _allowed_tools(ctx):
    """当前 profile 通过 AGENT_TOOLS 配置开放的工具名集合；与 allow_shell 无关。"""
    return {t["function"]["name"] for t in configured_tools(ctx.get("cfg") or {})}


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def prompt_loop_enabled(cfg):
    """当前 profile 是否开启工具回执 prompt 续跑；没配就是关。"""
    return _truthy((cfg or {}).get("AGENT_PROMPT_LOOP"))


def prompt_loop_max(cfg):
    raw = (cfg or {}).get("AGENT_PROMPT_LOOP_MAX")
    try:
        num = int(str(raw).strip())
    except (TypeError, ValueError):
        num = PROMPT_LOOP_MAX
    return max(1, min(num, PROMPT_LOOP_LIMIT))


def _parse_prompt_receipt(receipt):
    """认出工具回执里的向导契约：{ok=false, missing[非空], prompt[非空]}。

    认不出（不是JSON、已放行、没给下一轮 prompt）一律返回 None，交回原有流程。
    prompt 与 missing 必须同时成立：只回一个 prompt 字段的工具不触发续跑。
    """
    if not isinstance(receipt, str):
        return None
    text = receipt.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("ok") is True:
        return None
    prompt = data.get("prompt")
    missing = data.get("missing")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    if not isinstance(missing, list) or not missing:
        return None
    return data


def _extract_json_value(text):
    """从模型回复里取JSON：整体解析 → 去代码块 → 取首尾括号之间的片段。

    关卡材料既有对象（business、solution）也有数组（risks），两种括号都认。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    fence = re.match(r"^```[A-Za-z0-9_-]*\s*\n?(.*?)\n?```$", raw, re.S)
    if fence:
        candidates.append(fence.group(1).strip())
    for chunk in list(candidates):
        starts = [i for i in (chunk.find("{"), chunk.find("[")) if i >= 0]
        if not starts:
            continue
        start = min(starts)
        end = max(chunk.rfind("}"), chunk.rfind("]"))
        if end > start:
            candidates.append(chunk[start:end + 1])
    for chunk in candidates:
        try:
            return json.loads(chunk)
        except (TypeError, ValueError):
            continue
    return None


def _prompt_loop_receipt(receipt, rounds, gate="", output=None, stopped="",
                         materials=None):
    """把续跑结果做成一条回执：最终判定 + 最后一关模型产出，供外层模型收尾。

    判定原样保留，不替工具改 ok/missing；续跑信息单独放 prompt_loop，
    外层模型据此知道跑了几关、最后一关产出什么、为什么停下、材料攒到哪一步。
    """
    info = {"rounds": int(rounds), "last_gate": gate, "output": output}
    if materials is not None:
        info["materials"] = materials
    if stopped:
        info["stopped"] = stopped
    base = None
    if isinstance(receipt, str):
        try:
            base = json.loads(receipt)
        except (TypeError, ValueError):
            base = None
    if isinstance(base, dict):
        base = dict(base)
        base["prompt_loop"] = info
        return json.dumps(base, ensure_ascii=False)
    return json.dumps({"result": receipt, "prompt_loop": info}, ensure_ascii=False)


def _prompt_gate_type(name, gate):
    """按工具 inputSchema 取某一关材料的声明类型（string/array/object/空）。"""
    tool = default_registry().get(name)
    spec = getattr(tool, "spec", None) if tool is not None else None
    params = ((spec or {}).get("function") or {}).get("parameters") or {}
    arg = (params.get("properties") or {}).get(PROMPT_LOOP_ARG) or {}
    prop = (arg.get("properties") or {}).get(gate) or {}
    return prop.get("type") if isinstance(prop, dict) else None


def _coerce_gate_value(value, expected):
    """把模型产出对齐成工具声明的材料形状。

    模型节点吐的是 JSON 对象，材料未必是对象：solution 关的材料就是 output 字符串。
    声明 string / array 而模型多包了一层单键对象时取内层；对不上就原样交，
    由工具判 invalid，宿主不替它猜。
    """
    if expected == "string":
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            inner = value.get("output")
            if isinstance(inner, str):
                return inner
            if len(value) == 1:
                only = next(iter(value.values()))
                if isinstance(only, str):
                    return only
        return value
    if expected == "array":
        if isinstance(value, list):
            return value
        if isinstance(value, dict) and len(value) == 1:
            only = next(iter(value.values()))
            if isinstance(only, list):
                return only
        return value
    return value


def _prompt_context(messages):
    """续跑用的对话上下文：只留文本对话，去掉 system、tool 与工具空壳。

    节点 prompt 自己不携带用户原话，business 关还要靠它知道用户描述了哪个业务；
    工具回执（尤其是刚拿到的超长 prompt）不回灌，避免把契约文本又喂一遍。
    """
    lines = []
    for msg in messages or []:
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        body = (msg.get("content") or "").strip()
        if not body:
            continue
        if len(body) > PROMPT_LOOP_CONTEXT_CHARS:
            body = body[:PROMPT_LOOP_CONTEXT_CHARS] + "…（已截断）"
        lines.append(f"{'用户' if role == 'user' else '助手'}：{body}")
    return "\n\n".join(lines[-PROMPT_LOOP_CONTEXT_TURNS:])


def _prompt_continuation(name, args, receipt, ctx, messages=None):
    """按工具回执里的 prompt 续跑，返回最终回执文本。

    一环：模型按 prompt 产出 JSON → 以 missing[0] 为键回填进 materials →
    带全量材料重调同一工具。跑到工具放行（回执不再是向导契约）、prompt 为空、
    轮数上限或任一步失败为止。失败只停在这里并把现状带回，不假装成功。
    """
    data = _parse_prompt_receipt(receipt)
    if data is None:
        return receipt
    cfg = ctx.get("cfg") or {}
    mock = bool(ctx.get("mock"))
    materials = args.get(PROMPT_LOOP_ARG)
    materials = copy.deepcopy(materials) if isinstance(materials, dict) else {}
    context_text = _prompt_context(messages)
    max_rounds = prompt_loop_max(cfg)
    started = time.time()
    profile = str(ctx.get("profile") or "")
    logx.log_event(
        "prompt_loop_start", channel=ctx.get("channel", ""), profile=profile,
        tool=name, max_rounds=max_rounds,
        first_gate=str((data.get("missing") or [""])[0]),
    )
    rounds = 0
    gate = ""
    output = None
    stopped = ""

    def done(gate_="", output_=None, stopped_=""):
        return _prompt_loop_receipt(
            receipt, rounds, gate_, output_, stopped_, materials)

    while rounds < max_rounds:
        rounds += 1
        prompt = (data.get("prompt") or "").strip()
        gate = str((data.get("missing") or [""])[0])
        round_started = time.time()
        output = None
        for attempt in range(PROMPT_LOOP_PARSE_TRIES):
            ask = prompt
            if context_text:
                ask += "\n\n【对话上下文】\n" + context_text
            if attempt:
                ask += ("\n\n【格式提醒】上一次回复不是合法 JSON。"
                        "只返回 JSON 本体，不要解释、不要代码块、不要前后缀。")
            try:
                raw = chat_message(
                    [{"role": "system", "content": PROMPT_LOOP_SYSTEM},
                     {"role": "user", "content": ask}],
                    cfg, mock, allow_tools=False)
            except Exception as exc:
                stopped = "llm_error"
                logx.log_event(
                    "prompt_loop_end", level="error",
                    channel=ctx.get("channel", ""), profile=profile, tool=name,
                    rounds=rounds, gate=gate, stopped=stopped,
                    elapsed_ms=int((time.time() - started) * 1000),
                    error_type=logx.error_type(exc), error=logx.safe_error(exc),
                )
                return done(gate, stopped_=stopped)
            output = _extract_json_value((raw or {}).get("content") or "")
            if output is not None:
                break
        if output is None:
            stopped = "json_invalid"
            logx.log_event(
                "prompt_loop_end", level="warning",
                channel=ctx.get("channel", ""), profile=profile, tool=name,
                rounds=rounds, gate=gate, stopped=stopped,
                elapsed_ms=int((time.time() - started) * 1000),
            )
            return done(gate, stopped_=stopped)
        material = _coerce_gate_value(output, _prompt_gate_type(name, gate))
        if (isinstance(output, dict)
                and str(output.get("is_ai_complete", "")).strip() == "0"
                and str(output.get("follow_up_question") or "").strip()):
            # 模型自报没理解透、要追问：追问循环归宿主面对用户，不在这里重跑同一关。
            # 未放行的材料仍然攒着，下一轮补完再交，服务端无状态、材料就是状态。
            stopped = "follow_up"
            if gate:
                materials[gate] = material
            logx.log_event(
                "prompt_loop_end", channel=ctx.get("channel", ""),
                profile=profile, tool=name, rounds=rounds, gate=gate,
                stopped=stopped,
                elapsed_ms=int((time.time() - started) * 1000),
            )
            return done(gate, output, stopped)
        if gate:
            materials[gate] = material
        call_args = dict(args)
        call_args[PROMPT_LOOP_ARG] = materials
        try:
            ok, receipt = default_registry().call(name, call_args, ctx)
        except Exception as exc:
            stopped = "tool_error"
            logx.log_event(
                "prompt_loop_end", level="error",
                channel=ctx.get("channel", ""), profile=profile, tool=name,
                rounds=rounds, gate=gate, stopped=stopped,
                elapsed_ms=int((time.time() - started) * 1000),
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            return done(gate, output, stopped)
        if not ok:
            stopped = "tool_error"
            logx.log_event(
                "prompt_loop_end", level="error",
                channel=ctx.get("channel", ""), profile=profile, tool=name,
                rounds=rounds, gate=gate, stopped=stopped,
                elapsed_ms=int((time.time() - started) * 1000),
                error=logx.safe_text(receipt),
            )
            return done(gate, output, stopped)
        logx.log_event(
            "prompt_loop_round", channel=ctx.get("channel", ""), profile=profile,
            tool=name, round=rounds, gate=gate, ok=True,
            elapsed_ms=int((time.time() - round_started) * 1000),
        )
        data = _parse_prompt_receipt(receipt)
        if data is None:
            break
    else:
        stopped = "round_limit"
    logx.log_event(
        "prompt_loop_end", channel=ctx.get("channel", ""), profile=profile,
        tool=name, rounds=rounds, gate=gate, stopped=stopped,
        elapsed_ms=int((time.time() - started) * 1000),
    )
    return done(gate, output, stopped)


def _run_tool_loop(messages, ctx, allow_confirm=True, persist=True):
    """执行工具回环；respond 与 push 共用。

    最多 6 轮总调用：前 5 轮允许工具，最后 1 轮关闭工具保证产摘要。
    工具列表只取当前 profile 的 AGENT_TOOLS 配置，默认空=不开放；与 allow_shell
    （/sys 命令通道权限）互相独立。未配工具的 profile 不拿工具列表，也不执行任何
    模型返回的 tool_calls。
    persist=False 时不读写会话历史（定时任务推送）；allow_confirm=False 时
    propose 回 tool 错误、不渲染卡片。
    """
    key = _active_session_key(ctx)
    allowed_tools = _allowed_tools(ctx)
    tools_ok = bool(allowed_tools)
    for rnd in range(MAX_TOOL_ROUNDS):
        allow_tools = tools_ok and rnd < MAX_TOOL_ROUNDS - 1
        raw = _as_message(chat_message(
            messages, ctx["cfg"], ctx.get("mock", False), allow_tools=allow_tools))
        if not tools_ok:
            # 未配置工具的 profile：不保存、不执行模型返回的 tool_calls（双保险），
            # 避免留下没有 tool 回执的悬空 tool_calls 历史。
            content = (raw.get("content") or "").strip()
            if raw.get("tool_calls") and not content:
                content = "当前 profile 未开放工具调用"
            msg = {"role": "assistant", "content": content}
            messages.append(msg)
            if persist:
                _append_message(key, msg)
            return [text(content)]
        msg = {"role": "assistant", "content": raw.get("content")}
        if raw.get("tool_calls"):
            msg["tool_calls"] = raw["tool_calls"]
        messages.append(msg)
        if persist:
            _append_message(key, msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            return [text((msg.get("content") or "").strip())]
        # 本地兜底：只执行首个 call，其余补 tool 回执（兼容端点可能忽略 parallel_tool_calls:false）
        for idx, call in enumerate(calls):
            name, args, call_id = _tool_call_args(call)
            if idx > 0:
                tool_msg = {"role": "tool", "tool_call_id": call_id,
                            "content": "本轮不支持并行调用"}
                messages.append(tool_msg)
                if persist:
                    _append_message(key, tool_msg)
                continue
            tool = default_registry().get(name)
            if tool is None or name not in allowed_tools:
                receipt = (f"未知工具：{name}" if tool is None
                           else f"工具 {name} 未在当前 profile 开放")
                tool_msg = {"role": "tool", "tool_call_id": call_id,
                            "content": receipt}
                messages.append(tool_msg)
                if persist:
                    _append_message(key, tool_msg)
                continue
            if name == "probe":
                # 结果只回喂模型并落 history；不推 IM，不进 undelivered.jsonl
                result = _exec_probe(args.get("command") or "", ctx)
                tool_msg = {"role": "tool", "tool_call_id": call_id, "content": result}
                messages.append(tool_msg)
                if persist:
                    _append_message(key, tool_msg)
            elif name == "propose":
                cmd = _normalize_propose(args.get("command") or "")
                if not cmd:
                    receipt = "空命令，未渲染确认卡片"
                    tool_msg = {"role": "tool", "tool_call_id": call_id, "content": receipt}
                    messages.append(tool_msg)
                    if persist:
                        _append_message(key, tool_msg)
                    continue
                if not allow_confirm:
                    receipt = "当前渠道不支持确认卡片，未执行运维提议"
                    tool_msg = {"role": "tool", "tool_call_id": call_id, "content": receipt}
                    messages.append(tool_msg)
                    if persist:
                        _append_message(key, tool_msg)
                    continue
                tool_msg = {"role": "tool", "tool_call_id": call_id,
                            "content": "已渲染确认卡片，等待用户确认"}
                messages.append(tool_msg)
                if persist:
                    _append_message(key, tool_msg)
                # 本轮就此返回卡片，剩下的并行 call 也要补回执，否则悬空
                for rest in calls[idx + 1:]:
                    _, _, rest_id = _tool_call_args(rest)
                    tail = {"role": "tool", "tool_call_id": rest_id,
                            "content": "本轮不支持并行调用"}
                    messages.append(tail)
                    if persist:
                        _append_message(key, tail)
                return [confirm(_pend(cmd, ctx), cmd)]
            else:
                ok, receipt = default_registry().call(name, args, ctx)
                if ok and prompt_loop_enabled(ctx.get("cfg")):
                    receipt = _prompt_continuation(name, args, receipt, ctx, messages)
                tool_msg = {"role": "tool", "tool_call_id": call_id,
                            "content": receipt}
                messages.append(tool_msg)
                if persist:
                    _append_message(key, tool_msg)
    final = "工具调用轮次已达上限，请简化请求。"
    if persist:
        _append_message(key, {"role": "assistant", "content": final})
    return [text(final)]


def respond(content, ctx):
    """被动回复。返回动作列表；空列表表示本层决定什么都不发。"""
    content = (content or "").strip()
    if not content:
        return []
    key = _active_session_key(ctx)

    command_out = match_command(content, ctx)
    if command_out is not None:
        # 空串表示内容已经流式推完，本层不再补发
        return [text(command_out)] if command_out else []

    if content.rstrip("。.!！ ").strip() in CLEAR_MEMORY_WORDS:
        profile = str(ctx.get("profile") or "").strip()
        if not profile:
            return [text("当前会话没有 profile，无法清除长期记忆。")]
        try:
            from profile_memory import clear_profile_memory
            ok = clear_profile_memory(profile)
        except Exception as exc:
            logx.log_event("orchestrator_memory_clear_failed", level="error", message=f"[编排层] 清除长期记忆异常：{exc}")
            ok = False
        return [text("已清除你的长期记忆。" if ok
                     else "清除长期记忆失败，请稍后再试。")]

    ext = extension()
    handler = getattr(ext, "handle", None) if ext is not None else None
    if callable(handler):
        try:
            acted = handler(content, ctx)
        except Exception as exc:
            logx.log_event("orchestrator_extension_handle_failed", level="error", message=f"[编排层] 扩展 handle() 异常：{exc}")
            acted = None
        if acted:
            return list(acted)

    user_message = _compose_user_message(content, ctx)
    messages = [{"role": "system", "content": _system_prompt(key, ctx)}]
    messages.extend(_clean_history(store().history(key)))
    messages.append({"role": "user", "content": user_message})
    _append_history(key, "user", user_message)
    return _run_tool_loop(messages, ctx, allow_confirm=_confirm_supported(ctx), persist=True)


def push(prompt, cfg, agent_name=""):
    """主动推送：复用工具回环但不读写历史、不渲染卡片。"""
    home = _load_home() or {}
    channel = home.get("name") or "定时任务"
    chat_id = home.get("chat_id") or ""
    ctx = {"cfg": cfg, "mock": False, "channel": channel, "chat_id": chat_id,
           "allow_shell": profile_allows_shell(cfg),
           "trace_id": logx.current_trace_id()}
    runtime = _ensure_plugin_runtime()
    messages = [
        {"role": "system", "content": build_system_prompt(
            agent_name=agent_name, channel=channel,
            has_tools=bool(configured_tools(cfg)),
            has_shell=profile_allows_shell(cfg),
            max_tool_rounds=MAX_TOOL_ROUNDS,
            skills_prompt=runtime.skill_prompt(cfg) if runtime is not None else None)},
        {"role": "user", "content": prompt},
    ]
    return _run_tool_loop(messages, ctx, allow_confirm=False, persist=False)


# ---------------------------------------------------------------- 确认


_PENDING = {}
_PENDING_LOCK = threading.Lock()


def _prune_pending():
    now = time.time()
    for pid, item in list(_PENDING.items()):
        if now - item[1] > PENDING_TTL:
            del _PENDING[pid]
    while len(_PENDING) > PENDING_LIMIT:
        oldest = min(_PENDING, key=lambda p: _PENDING[p][1])
        del _PENDING[oldest]


def _pend(cmd, ctx):
    """登记一条待确认的 /sys 动作，返回取件 id。"""
    with _PENDING_LOCK:
        _prune_pending()
        pid = uuid.uuid4().hex[:8]
        _PENDING[pid] = (
            cmd, time.time(), ctx.get("channel", ""),
            ctx.get("chat_id", ""), ctx.get("sender", ""),
            ctx.get("profile", ""),
        )
    return pid


def _confirm_supported(ctx):
    """接入层自报是否已实现确认卡片渲染与回传。"""
    return bool(ctx.get("confirm_supported"))


def _append_history(key, role, content):
    """回写会话历史；后端抖动只记日志，不阻断命令结果回显。"""
    try:
        store().append(key, role, content)
    except Exception as exc:
        logx.log_event("orchestrator_history_write_failed", level="error", message=f"[编排层] 会话历史回写失败: {exc}")


def _append_message(key, msg):
    """回写完整消息 dict（含 tool_calls / tool_call_id），供原生 Function calling 复现。"""
    extra = {k: v for k, v in msg.items() if k not in ("role", "content")}
    try:
        store().append(key, msg.get("role", "assistant"), msg.get("content"), extra)
    except TypeError:
        # 外部存储若仍是 append(key, role, content) 老签名，降级保留文本
        if extra:
            logx.log_event("orchestrator_store_tool_fields_unsupported", level="warning", message="[编排层] 存储不支持 tool 扩展字段，工具回环可能不完整")
        _append_history(key, msg.get("role", "assistant"), msg.get("content"))
    except Exception as exc:
        logx.log_event("orchestrator_history_write_failed", level="error", message=f"[编排层] 会话历史回写失败: {exc}")


def purge_session(profile, channel, chat_id, bot_id="", corp_id="", user_id=""):
    """删除某个会话的全部历史与待确认命令（渠道侧要求删除用户信息时调用）。

    同时清旧键与带bot_id的新键；返回是否清掉了历史存储。外部存储若未实现
    clear()/delete()，历史无法删除，返回 False，由调用方记录告警。
    """
    ctx = {"profile": profile, "channel": channel, "chat_id": chat_id,
           "bot_id": bot_id, "corp_id": corp_id, "sender": user_id or chat_id}
    keys = {_legacy_session_key(ctx), _session_key(ctx)}
    st = store()
    fn = getattr(st, "clear", None) or getattr(st, "delete", None)
    cleared = False
    if callable(fn):
        for key in keys:
            try:
                fn(key)
                cleared = True
            except Exception as exc:
                logx.log_event("orchestrator_history_clear_failed", level="error", message=f"[编排层] 清除会话历史失败: {exc}")
    with _PENDING_LOCK:
        for pid, item in list(_PENDING.items()):
            if (len(item) >= 6 and item[5] == profile
                    and item[2] == channel and item[3] == chat_id):
                del _PENDING[pid]
    return cleared


def on_choice(ctx, choice_id, accept=True):
    """按钮回传。只执行本会话登记过的那条动作，不接受任何渠道回传的命令正文。"""
    with _PENDING_LOCK:
        item = _PENDING.pop(choice_id, None)
    if item is None or not accept:
        return []
    cmd, ts, channel, chat_id, sender = item[:5]
    profile = item[5] if len(item) > 5 else ""
    if time.time() - ts > PENDING_TTL:
        return []
    if (channel, chat_id) != (ctx.get("channel", ""), ctx.get("chat_id", "")):
        logx.log_event("orchestrator_choice_cross_session_dropped", level="warning", message="[编排层] 丢弃跨会话的确认请求")
        return []
    if (sender or "") != (ctx.get("sender") or ""):
        logx.log_event("orchestrator_choice_other_sender_dropped", level="warning", message="[编排层] 丢弃他人代点的确认请求")
        return []
    if (profile or "") != (ctx.get("profile") or ""):
        logx.log_event("orchestrator_choice_cross_profile_dropped", level="warning", message="[编排层] 丢弃跨profile的确认请求")
        return []
    # 走 match_command 而不是直接跑 shell：确认件不能绕过授权与渠道开关，
    # /sys 与 /sethome、/update、/status 共用一套入口
    result = match_command(cmd, ctx) or ""
    # 命令与结果回写历史：命令记为 user（旁白前缀），结果记为 assistant 旁白，
    # 避免中段 system 角色被非首位 system 透传的供应商拒掉；当下不再额外调模型。
    # 流式模式下结果已经推完、这里拿到空串，历史记一句旁白留痕。
    _append_history(key=_active_session_key(ctx), role="user", content=f"【已执行命令】{cmd}")
    _append_history(
        key=_active_session_key(ctx),
        role="assistant",
        content=f"【命令执行结果】{result or '（已流式回显到当前会话）'}",
    )
    return [text(result)] if result else []


# ---------------------------------------------------------------- 未送达

_undelivered_writes = 0
# 追加来自 pump / reader / 心跳三类线程，压缩是截断重写同一文件：
# 不加锁就可能一边追加一边被重写覆盖，恰好丢掉唯一的存档。全程串行。
_undelivered_lock = threading.RLock()


def _undelivered_key(ctx):
    bot_id = str(ctx.get("bot_id") or "").strip()
    corp_id = str(ctx.get("corp_id") or "").strip()
    if bot_id or corp_id:
        return _session_key(ctx)
    base = f"{ctx.get('channel', '')}|{ctx.get('chat_id', '')}"
    profile = (ctx.get("profile") or "").strip()
    return f"{profile}|{base}" if profile else base


# 每条 /sys 各有一个发送线程，两条长命令重叠时会同时打同一会话。
# 按会话串行化 notify，才真正兑现"不并发打渠道、消息不乱序"。
_send_locks = {}
_send_locks_guard = threading.Lock()


def _send_lock(ctx):
    key = _undelivered_key(ctx)
    with _send_locks_guard:
        lk = _send_locks.get(key)
        if lk is None:
            lk = _send_locks[key] = threading.Lock()
        return lk


def _pending_undelivered(ctx):
    """统计当前会话在通道之外留存的未送达条数。"""
    key = _undelivered_key(ctx)
    count = 0
    try:
        with _undelivered_lock:          # 避开压缩重写的中间态
            with open(UNDELIVERED_FILE, encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        if json.loads(line).get("key") == key:
                            count += 1
                    except Exception:
                        continue
    except FileNotFoundError:
        return 0
    except Exception as exc:
        logx.log_event("orchestrator_undelivered_read_failed", level="error", message=f"[编排层] 读取未送达记录失败：{exc}")
    return count


def _compact_undelivered():
    """文件过大时只留最近若干条，避免长期运行无限增长。调用方持锁。"""
    try:
        with open(UNDELIVERED_FILE, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        if len(lines) <= UNDELIVERED_KEEP:
            return
        with open(UNDELIVERED_FILE, "w", encoding="utf-8") as f:
            f.writelines(lines[-UNDELIVERED_KEEP:])
        os.chmod(UNDELIVERED_FILE, 0o600)   # 重写会把权限按 umask 重置，收紧回来
    except Exception as exc:
        logx.log_event("orchestrator_undelivered_compact_failed", level="error", message=f"[编排层] 压缩未送达记录失败：{exc}")


def _record_undelivered(ctx, text):
    """渠道送不出去的原文落盘留档。

    这是 SSH 登录服务器后能查的存档，不是待重发队列：渠道故障不做兜底，
    也不会找机会把它再推一遍。
    """
    global _undelivered_writes
    rec = {"ts": int(time.time()), "key": _undelivered_key(ctx), "text": text}
    try:
        os.makedirs(os.path.dirname(UNDELIVERED_FILE), exist_ok=True)
        with _undelivered_lock:
            # 里面是命令原始输出，可能含 token、密码：只给属主读写
            fd = os.open(UNDELIVERED_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)      # 存量文件也收紧，不只管新建
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    fd = None
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            finally:
                if fd is not None:
                    os.close(fd)
            _undelivered_writes += 1
            if _undelivered_writes % 500 == 0:
                _compact_undelivered()
    except Exception as exc:
        logx.log_event("orchestrator_undelivered_write_failed", level="error", message=f"[编排层] 未送达内容落盘失败：{exc}")


# ---------------------------------------------------------------- 执行


def _exec_shell(cmd, ctx):
    """执行 /sys 命令；渠道支持进度回报时改为流式回显。

    notify 可调用时走流式：输出边产边推，三个条件谁先到就推哪次——
    攒够 STREAM_PUSH_CHARS 字符、满 HEARTBEAT_SEC 秒、命令结束。
    推送由单独线程串行消费队列，保证消息顺序，也避免多线程并发打渠道。
    没有 notify 的调用方（脚本或扩展直接调 respond）仍走一次性返回的老路径；
    三端 adapter 与本地 REPL 都提供了 notify，实际都走流式。

    输出总量不设上限：服务器产出多少就回显多少。渠道推得慢时由有界队列
    形成背压，命令随之变慢但不会被杀、内容也不丢。

    流式模式下内容已经边产边推完，函数返回空串，上层不会再发一遍。
    """
    notify = ctx.get("notify")
    if not callable(notify):
        return _sys_shell(cmd, ctx)

    outq = queue.Queue(maxsize=STREAM_QUEUE_MAX)
    lock = threading.Lock()      # 计数与缓冲
    orders = threading.Lock()    # 入队串行化，保证行序
    buf = []
    pending = 0
    pending_bytes = 0
    emitted = False
    push_failed = 0     # 渠道拒收的条数（重试后仍失败）
    put_dropped = 0     # 队列长时间满、入队超时的条数
    stop = threading.Event()
    started = time.time()

    def split_bytes(text):
        """按 UTF-8 字节切成不超过 STREAM_PUSH_BYTES 的若干段，不切断字符。"""
        pieces = []
        cur = []
        size = 0
        for ch in text:
            n = len(ch.encode("utf-8"))
            if size + n > STREAM_PUSH_BYTES and cur:
                pieces.append("".join(cur))
                cur = []
                size = 0
            cur.append(ch)
            size += n
        if cur:
            pieces.append("".join(cur))
        return pieces

    def emit(text):
        """推送唯一入口：按单条字节上限切分后逐条入队，保证顺序。

        feed（读线程）与 heartbeat（心跳线程）都会调进来，若不串行，两批的
        分片会在队列里交错，行序就乱了。所以整段入队都在 orders 锁里做。

        队列满即阻塞，形成背压。只有等满 STREAM_PUT_WAIT 仍进不去时才放弃，
        计一次丢弃并落盘留档——渠道挂死时不能把命令一起拖死，但丢掉的原文
        必须能在服务器上查到。
        """
        nonlocal put_dropped
        if not text:
            return
        with orders:
            for piece in split_bytes(text):
                deadline = time.time() + STREAM_PUT_WAIT
                while True:
                    try:
                        outq.put(piece, timeout=0.2)
                        break
                    except queue.Full:
                        if time.time() > deadline:
                            with lock:
                                put_dropped += 1
                            logx.log_event("orchestrator_push_queue_congested", level="error", message=f"[编排层] 推送队列持续拥塞，丢弃 {len(piece)} 字节")
                            _record_undelivered(ctx, piece)
                            break

    def deliver(text):
        """送达一条：抖动先重试一次，重试成功就当没发生过。

        失败有两种形态：渠道实现抛异常，或显式返回 False。后者必须当真，
        否则 adapter 内部吞掉错误、这里只看异常，就永远统计不到拒收。
        """
        for attempt in range(PUSH_RETRY + 1):
            try:
                with _send_lock(ctx):     # 同会话跨命令也串行，消息不乱序
                    res = notify(text)
            except Exception as exc:
                if attempt < PUSH_RETRY:
                    time.sleep(PUSH_RETRY_GAP)
                    continue
                logx.log_event("orchestrator_progress_report_failed", level="error", message=f"[编排层] 进度回报失败（已重试）：{exc}")
                return False
            if res is not False:
                return True
            if attempt < PUSH_RETRY:
                time.sleep(PUSH_RETRY_GAP)
        logx.log_event("orchestrator_progress_report_undelivered", level="error", message="[编排层] 进度回报失败（渠道返回未送达，已重试）")
        return False

    def pump():
        """唯一的发送出口：串行取队列；送不出去的原文落盘留档，不影响命令继续跑。

        队列排空后补一条送达统计。统计若也送不出去，只记服务端日志——
        渠道故障不做兜底，也不找时机跨次数补报。
        """
        nonlocal push_failed
        while True:
            item = outq.get()
            if item is None:
                break
            if not deliver(item):
                with lock:
                    push_failed += 1
                _record_undelivered(ctx, item)
        with lock:
            failed = push_failed
            dropped = put_dropped
        if failed or dropped:
            parts = []
            if failed:
                parts.append(f"渠道拒收 {failed} 条")
            if dropped:
                parts.append(f"队列拥塞丢弃 {dropped} 条")
            notice = "…（有内容未送达：" + "、".join(parts) + f"，原文见 {UNDELIVERED_FILE}）"
            deliver(notice)

    def feed(text):
        """读线程回调：攒可见文本，够量立即交出去，不再等心跳。"""
        nonlocal pending, pending_bytes, emitted
        if not text:
            return
        payload = ""
        with lock:
            buf.append(text)
            pending += len(text)
            pending_bytes += len(text.encode("utf-8"))
            emitted = True
            if pending >= STREAM_PUSH_CHARS or pending_bytes >= STREAM_PUSH_BYTES:
                payload = "".join(buf)
                buf.clear()
                pending = 0
                pending_bytes = 0
        if payload:
            emit(payload)

    def heartbeat():
        """到点兜底：这段时间有产出就推产出，一点没动才报计时。"""
        nonlocal pending, pending_bytes
        while not stop.wait(HEARTBEAT_SEC):
            with lock:
                payload = "".join(buf)
                buf.clear()
                pending = 0
                pending_bytes = 0
            if stop.is_set():
                return
            if payload:
                emit(payload)
            else:
                emit(f"仍在执行，已 {int(time.time() - started)} 秒")

    sender = logx.spawn(pump, name="nopass-shell-pump")
    beater = logx.spawn(heartbeat, name="nopass-shell-heartbeat")
    sender.start()
    beater.start()

    status = ""
    try:
        status = _sys_shell_stream(cmd, ctx, feed)
    finally:
        stop.set()
        beater.join(timeout=1)
        with lock:
            tail = "".join(buf)
            buf.clear()
            pending = 0
            pending_bytes = 0
        final = []
        if tail.strip():
            final.append(tail.rstrip("\n"))
        if status:
            final.append(status)
        if not final and not emitted:
            final.append("(无输出)")
        if final:
            emit("\n".join(final))
        # 结束哨兵同样不能无限等：渠道卡死、队列塞满时，卡在这里会让整条
        # 命令线程挂住，60s 自保就失效了。投不进去由 daemon 线程随进程退出。
        try:
            outq.put(None, timeout=1)
        except queue.Full:
            logx.log_event("orchestrator_sender_sentinel_enqueue_failed", level="warning", message="[编排层] 结束哨兵未能入队，发送线程由进程退出回收")
        sender.join(timeout=5)
        if sender.is_alive():
            logx.log_event("orchestrator_sender_not_finished", level="warning", message="[编排层] 发送线程仍在收尾，后续消息可能与本轮交错")
    return ""


# ---------------------------------------------------------------- 授权


def _sys_allowed(ctx):
    """命令通道授权：只看当前 profile 的 allow_shell。

    profile 本身由映射表 `(bot_id, uid) -> profile` 授权，不存在管理员通道或本机豁免。
    """
    return bool(ctx.get("allow_shell"))


def _deny_message():
    return (
        "命令通道未在当前 profile 开放。请管理员在 "
        "/etc/nopass-agent/profiles/<profile>.env 配置 AGENT_ALLOW_SHELL=true。"
    )


# ---------------------------------------------------------------- 命令


def _exec_probe(command, ctx):
    """原生 probe 工具调用：不设命令白名单，靠账号权限与网络权限两层硬隔离兜底。

    不走 allow_shell / _sys_allowed（那是人发 /sys 带外命令的授权模型）；
    整条命令交给 sh -c，管道、重定向、引号按 shell 语义执行；隔离边界不变。
    结果只回喂模型并落 history，不推 IM、不进 undelivered.jsonl。
    """
    command = str(command or "")
    if not command.strip():
        return "（空命令）"
    return _sandbox_shell(["sh", "-c", command], ctx)


def match_shell(text, ctx):
    """/sys 通道。返回执行结果文本；非 /sys 消息返回 None（走聊天）。"""
    text = (text or "").strip()
    if not text.startswith(COMMAND_PREFIX):
        return None
    if not ctx.get("allow_shell"):
        return "/sys 命令通道未在此渠道开放（仅个人助理开放，对外渠道一律关闭）。"
    if not _sys_allowed(ctx):
        return _deny_message()
    cmd = text[len(COMMAND_PREFIX):].strip()
    if not cmd:
        return "用法：/sys <shell 命令>。定时任务见 /status 与 /etc/cron.d/nopass-agent-*。"
    return _exec_shell(cmd, ctx)


def cmd_sethome(ctx):
    """把当前会话登记为推送/运维主渠道，并保存完整会话身份。"""
    chat_id = str(ctx.get("chat_id") or "").strip()
    sender = str(ctx.get("sender") or ctx.get("user_id") or "").strip()
    target_id = chat_id or sender
    if not target_id:
        return "拿不到当前会话 ID，无法设置主渠道。"
    name = ctx.get("channel", "飞书")
    key = CHANNEL_KEYS.get(name, "feishu")
    os.makedirs(os.path.dirname(HOME_FILE), exist_ok=True)
    with open(HOME_FILE, "w") as fh:
        json.dump(
            {
                "channel": key,
                "name": name,
                "chat_id": chat_id,
                "target_id": target_id,
                "sender": sender,
                "user_id": sender,
                "bot_id": ctx.get("bot_id", ""),
                "corp_id": ctx.get("corp_id", ""),
                "session_key": _session_key(ctx),
                "set_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
    return f"已把「{name}」设为主渠道：定时任务推送与运维消息将发到这里。"


def cmd_status(ctx=None):
    lines = ["【运行状态】"]
    for cn, name in (("企微", "nopass-agent"), ("钉钉", "nopass-agent-dingtalk"),
                     ("飞书", "nopass-agent-feishu"),
                     ("微信服务号", "nopass-agent-wechat-service")):
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True)
        lines.append(f"- {cn}服务: {r.stdout.strip()}")
    r = subprocess.run(
        ["dpkg-query", "-W", "-f=${Version}", "python3-nopass-agent"],
        capture_output=True, text=True,
    )
    lines.append(f"- 主体 deb 版本: {r.stdout.strip()}")
    runtime = _ensure_plugin_runtime()
    if runtime is not None:
        lines.extend(runtime.describe_status((ctx or {}).get("cfg")))
    home = _load_home()
    if home:
        lines.append(f"- 主渠道: {home.get('name')}（设置于 {home.get('set_at')}）")
    else:
        lines.append("- 主渠道: 未设置（发 /sethome 登记当前会话）")
    jobs = glob.glob("/etc/cron.d/nopass-agent-*")
    lines.append(f"- 定时任务: {len(jobs)} 个（/etc/cron.d）")

    backend = store()
    lines.append(f"- 会话存储: {getattr(backend, 'name', type(backend).__name__)}")
    ext = extension()
    lines.append(f"- 扩展: {getattr(ext, '__name__', '') or '未挂载'}")
    with _PENDING_LOCK:
        _prune_pending()
        waiting = len(_PENDING)
    lines.append(
        f"- 确认卡片: {'支持' if ctx and _confirm_supported(ctx) else '不支持'}"
        f"（待确认 {waiting} 条）"
    )
    # 渠道拒收的内容只在磁盘存档；用户主动查 /status 时一并显示存档条数
    pending_undelivered = _pending_undelivered(ctx or {})
    if pending_undelivered:
        lines.append(
            f"- 未送达: {pending_undelivered} 条（原文 {UNDELIVERED_FILE}）"
        )
    else:
        lines.append("- 未送达: 无")

    r = subprocess.run(["df", "-h", "/"], capture_output=True, text=True)
    lines.append("- 磁盘: " + r.stdout.strip().splitlines()[-1])
    r = subprocess.run(["free", "-m"], capture_output=True, text=True)
    mem = [l for l in r.stdout.splitlines() if l.startswith("Mem")]
    if mem:
        parts = mem[0].split()
        lines.append(f"- 内存: 已用 {parts[2]}M / 可用 {parts[6]}M")
    return "\n".join(lines)


class _ReleaseError(Exception):
    """Release 元数据取不到或不合规，文案直接给运维看。"""


def _http_get_bytes(url, token="", accept="application/octet-stream", timeout=120):
    """取一个地址的原始字节。公开仓库的资产走匿名下载，不带任何凭据。"""
    headers = {"User-Agent": "nopass-agent-updater", "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _release_json(token=""):
    """取最新一份正式 Release（草稿与预发布不算）。"""
    url = f"{RELEASE_API}/latest"
    try:
        raw = _http_get_bytes(
            url, token=token, accept="application/vnd.github+json", timeout=60
        )
    except urllib.error.HTTPError as exc:
        # GitHub 把原因写在响应体里（比如 403 多半是匿名 API 额度用完），照抄给运维
        try:
            detail = json.loads(exc.read()).get("message") or ""
        except Exception:
            detail = ""
        if exc.code == 404:
            raise _ReleaseError(f"GitHub 上还没有发布：{url}")
        raise _ReleaseError(
            f"查询 Release 失败：HTTP {exc.code}" + (f"（{detail}）" if detail else "")
        )
    except (urllib.error.URLError, OSError) as exc:
        raise _ReleaseError(f"连不上 GitHub：{exc}")
    try:
        return json.loads(raw)
    except ValueError:
        raise _ReleaseError("Release 元数据不是合法 JSON")


def _pick_assets(release):
    """按 <包名>_<版本>_all.deb 挑包，返回 {包名或 RELEASE_SUMS: (文件名, 下载地址)}。

    版本号由发布流水线写进文件名，这里不做任何拼接，认最新的那份 Release 自报的名字。
    包名之间本身是前缀关系，所以包名后面必须紧跟 `_`，否则 python3-nopass-agent
    会把各连接器包也吃进来。
    """
    picked = {}
    for asset in release.get("assets") or []:
        name = (asset.get("name") or "").strip()
        url = (asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        if name == RELEASE_SUMS:
            picked[RELEASE_SUMS] = (name, url)
            continue
        for pkg in DEB_PKGS:
            if pkg not in picked and re.fullmatch(re.escape(pkg) + r"_.+_all\.deb", name):
                picked[pkg] = (name, url)
    return picked


def _parse_sums(raw):
    """解析 SHA256SUMS：返回 {文件名: 摘要}，格式不对的行跳过。"""
    sums = {}
    for line in (raw or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), os.path.basename(parts[1].lstrip("*"))
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            sums[name] = digest
    return sums


def _host_arch():
    """本机 dpkg 架构；拿不到时返回空串，调用方只接受 Architecture: all。"""
    r = _run_cmd("dpkg --print-architecture", timeout=30)
    return (r.stdout or "").strip()


def _installed_pkg_versions():
    """返回本机已安装的主体/连接器/插件包 {包名: 版本}。"""
    r = _run_cmd(
        "dpkg-query -W -f='${Package}\\t${Version}\\t${Status}\\n' "
        "'python3-nopass-agent*' 'nopass-agent-plugin-*'",
        timeout=60,
    )
    installed = {}
    prefixes = (CORE_PKG, PLUGIN_PKG_PREFIX)
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        pkg, ver = parts[0], parts[1]
        status = " ".join(parts[2:])
        if (pkg.startswith(prefixes)
                and "install ok installed" in status):
            installed[pkg] = ver
    return installed


def _plugin_versions(installed):
    return {
        pkg: ver for pkg, ver in installed.items()
        if pkg.startswith(PLUGIN_PKG_PREFIX)
    }


def _target_core_pkgs(installed):
    """主体总是升级；连接器只升级本机已经安装的。"""
    return [CORE_PKG] + [pkg for pkg in CONNECTOR_PKGS if pkg in installed]


def _pick_plugin_assets(release, installed, host_arch=""):
    """只从 Release 里挑本机已安装插件的 deb，返回 {包名: (文件名, 地址, 版本)}。

    未安装的插件即使 Release 里有资产也不选；同版本不重装；非 all 包要求架构匹配。
    """
    wanted = {}
    for asset in release.get("assets") or []:
        name = (asset.get("name") or "").strip()
        url = (asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        m = _PLUGIN_DEB_RE.fullmatch(name)
        if not m:
            continue
        pkg, ver, arch = m.groups()
        old = installed.get(pkg)
        if old is None or ver == old:
            continue
        if arch != "all" and arch != host_arch:
            continue
        prev = wanted.get(pkg)
        if prev is not None and prev[2] == ver:
            prev_is_all = prev[0].endswith("_all.deb")
            if arch == "all" or prev_is_all:
                continue
        wanted[pkg] = (name, url, ver)
    return wanted


def _local_debs(dest):
    """从本地打包目录按 <包名>_<版本>_all.deb 挑包，返回 {包名: 路径}。"""
    picked = {}
    for path in glob.glob(os.path.join(dest, "*.deb")):
        name = os.path.basename(path)
        for pkg in DEB_PKGS:
            if pkg not in picked and re.fullmatch(re.escape(pkg) + r"_.+_all\.deb", name):
                picked[pkg] = path
    return picked


def _local_plugin_debs(dest, installed):
    """从本地打包目录挑已安装插件的 deb，返回 [路径]。未安装插件不选。"""
    paths = []
    for path in sorted(glob.glob(os.path.join(dest, "*.deb"))):
        m = _PLUGIN_DEB_RE.fullmatch(os.path.basename(path))
        if m and m.group(1) in installed:
            paths.append(path)
    return paths


def _install_debs(paths, out, allow_downgrades=False):
    """安装给定 deb 并延迟重启；成功返回 None，失败返回错误文案。"""
    before = _run_cmd("dpkg-query -W -f='${Version}' python3-nopass-agent", timeout=60)
    before_ver = (before.stdout or "").strip() or "未安装"

    # 同版本号重装时 apt 会判「已是最新」直接跳过，必须 --reinstall，
    # 否则 /update 报成功但机器上什么都没换。release 通道允许降级，
    # 否则从 develop 快照包切回 release 时会因版本号更高被 apt 拒绝。
    opts = "-y --reinstall --no-install-recommends"
    if allow_downgrades:
        opts += " --allow-downgrades"
    r = _run_cmd(
        f"sudo apt-get install {opts} "
        + " ".join(shlex.quote(p) for p in paths),
        timeout=600,
    )
    if r.returncode != 0:
        return "安装失败：\n" + (r.stderr or r.stdout)[-800:]
    after = _run_cmd("dpkg-query -W -f='${Version}' python3-nopass-agent", timeout=60)
    after_ver = (after.stdout or "").strip() or "未知"
    out.append(f"已安装 {len(paths)} 个包：{before_ver} -> {after_ver}")

    # 关键：restart 会杀掉正在处理本命令的服务进程，必须延迟异步执行，
    # 让本条回复先送达，5 秒后服务再重启。
    _run_cmd("(sleep 5 && sudo systemctl daemon-reload && sudo systemctl restart "
             "nopass-agent-receive nopass-agent nopass-agent-dingtalk "
             "nopass-agent-feishu nopass-agent-wechat-service) "
             ">/dev/null 2>&1 &")
    out.append("服务将在 5 秒后重启（本条消息先送达）")
    return None


def _update_from_release(out, token=""):
    """release 通道：GitHub Release 取已构建 deb -> 校验 sha256 -> 安装。"""
    try:
        release = _release_json(token)
    except _ReleaseError as exc:
        return str(exc)
    tag = (release.get("tag_name") or "").strip()
    if not tag:
        return "Release 元数据里没有 tag_name，无法确认装的是哪个版本。"
    published = (release.get("published_at") or "")[:10]
    out.append(f"发布: {tag}" + (f"（{published}）" if published else ""))

    assets = _pick_assets(release)
    installed = _installed_pkg_versions()
    core_pkgs = _target_core_pkgs(installed)
    missing = [n for n in core_pkgs + [RELEASE_SUMS] if n not in assets]
    if missing:
        return f"{tag} 缺少资产：" + "、".join(missing) + "\n已中止，本机未做任何改动。"

    installed_plugins = _plugin_versions(installed)
    host_arch = _host_arch() if installed_plugins else ""
    plugin_assets = _pick_plugin_assets(release, installed_plugins, host_arch)

    try:
        sums = _parse_sums(
            _http_get_bytes(assets[RELEASE_SUMS][1], timeout=60).decode(
                "utf-8", "replace"
            )
        )
    except (urllib.error.URLError, OSError) as exc:
        return f"下载 SHA256SUMS 失败：{exc}"
    # 没有摘要的包一律不装：不校验就等于把 Release 上的字节直接提权装进系统。
    selected = [assets[p][0] for p in core_pkgs]
    selected += [item[0] for item in plugin_assets.values()]
    lacks = [name for name in selected if name not in sums]
    if lacks:
        return (
            "SHA256SUMS 里没有这些包的摘要：" + "、".join(lacks)
            + "\n已中止，本机未做任何改动。"
        )

    # 按 tag 分子目录留档：回滚时可以直接拿上一版的包重装。
    dest = os.path.join(DEB_OUT, re.sub(r"[^A-Za-z0-9._-]", "_", tag))
    os.makedirs(dest, exist_ok=True)
    paths = []
    download_items = [(assets[pkg][0], assets[pkg][1]) for pkg in core_pkgs]
    download_items += [(item[0], item[1]) for item in plugin_assets.values()]
    for name, url in download_items:
        try:
            data = _http_get_bytes(url)
        except (urllib.error.URLError, OSError) as exc:
            return f"下载 {name} 失败：{exc}"
        got = hashlib.sha256(data).hexdigest()
        if got != sums[name]:
            return (
                f"{name} 校验不符：\n  期望 {sums[name]}\n  实际 {got}"
                "\n已中止，本机未做任何改动。"
            )
        path = os.path.join(dest, name)
        with open(path, "wb") as fh:
            fh.write(data)
        paths.append(path)
    out.append(f"已下载并校验 {len(paths)} 个包 -> {dest}")
    if plugin_assets:
        out.append(
            "将升级已安装插件："
            + "、".join(
                f"{pkg} {installed_plugins[pkg]} -> {meta[2]}"
                for pkg, meta in plugin_assets.items()
            )
        )
    err = _install_debs(paths, out, allow_downgrades=True)
    if err:
        return err
    return "\n".join(out)


def _update_from_develop(out, token=""):
    """develop 通道：拉 main 最新源码 -> 编译成 deb -> 安装。"""
    repo_url = UPDATE_GIT_URL
    if token:
        repo_url = f"https://x-access-token:{token}@github.com/{UPDATE_REPO}.git"
    qrepo = shlex.quote(UPDATE_DIR)
    qurl = shlex.quote(repo_url)
    if not os.path.isdir(os.path.join(UPDATE_DIR, ".git")):
        os.makedirs(os.path.dirname(UPDATE_DIR), exist_ok=True)
        r = _run_cmd(
            f"git clone --depth 1 --single-branch --branch {UPDATE_BRANCH} "
            f"{qurl} {qrepo}",
            timeout=600,
        )
        if r.returncode != 0:
            return "clone 失败：\n" + (r.stderr or r.stdout)[-800:]
        out.append(f"已 clone {UPDATE_BRANCH} 分支")
    else:
        # 旧包 clone 时可能把过期 PAT 内嵌进 origin URL，pull 会直接 401/403；
        # 每次更新前按当前策略重设 origin，避免卡在旧凭据上。
        _run_cmd(f"git -C {qrepo} remote set-url origin {qurl}", timeout=60)
        r = _run_cmd(
            f"git -C {qrepo} fetch --depth 1 origin {UPDATE_BRANCH}", timeout=300
        )
        if r.returncode != 0:
            return f"拉取 {UPDATE_BRANCH} 失败：\n" + (r.stderr or r.stdout)[-800:]
        r = _run_cmd(
            f"git -C {qrepo} checkout -f -B {UPDATE_BRANCH} FETCH_HEAD", timeout=60
        )
        if r.returncode != 0:
            return "更新工作区失败：\n" + (r.stderr or r.stdout)[-800:]
        r = _run_cmd(f"git -C {qrepo} rev-parse --short HEAD", timeout=30)
        out.append(
            f"已更新 {UPDATE_BRANCH} 分支: " + ((r.stdout or "").strip() or "未知提交")
        )

    stamp = time.strftime("develop-%Y%m%d-%H%M%S", time.gmtime())
    dest = os.path.join(DEB_OUT, stamp)
    os.makedirs(dest, exist_ok=True)
    src_dir = os.path.join(UPDATE_DIR, "src")
    builder = os.path.join(UPDATE_DIR, "packaging", "build_debs.py")
    # 清掉可能从进程环境继承的 NOPASS_VER，让打包器按快照号生成递增版本。
    r = _run_cmd(
        "env -u NOPASS_VER "
        f"NOPASS_SRC={shlex.quote(src_dir)} NOPASS_OUT={shlex.quote(dest)} "
        f"/usr/bin/python3 {shlex.quote(builder)}",
        timeout=900,
    )
    if r.returncode != 0:
        return "打包失败：\n" + (r.stderr or r.stdout)[-800:]
    picked = _local_debs(dest)
    installed = _installed_pkg_versions()
    core_pkgs = _target_core_pkgs(installed)
    missing = [pkg for pkg in core_pkgs if pkg not in picked]
    if missing:
        return (
            "打包不完整，缺少：" + "、".join(missing)
            + "\n" + (r.stdout or "")[-400:]
        )
    out.append(f"已编译 {UPDATE_BRANCH} 并生成 {len(picked)} 个包 -> {dest}")
    plugin_paths = _local_plugin_debs(dest, _plugin_versions(installed))
    if plugin_paths:
        out.append(
            "将升级已安装插件："
            + "、".join(os.path.basename(path) for path in plugin_paths)
        )
    err = _install_debs([picked[pkg] for pkg in core_pkgs] + plugin_paths, out,
                        allow_downgrades=False)
    if err:
        return err
    return "\n".join(out)


def cmd_update(cfg=None):
    """按公共 env 的 UPDATE_CHANNEL 选择 release / develop 通道执行更新。"""
    if cfg is None:
        cfg = load_config()
    raw = str((cfg or {}).get("UPDATE_CHANNEL") or "release").strip().lower()
    if raw not in UPDATE_CHANNELS:
        return (
            f"UPDATE_CHANNEL 配置无效：{raw or '空'}"
            f"（只能 {' / '.join(UPDATE_CHANNELS)}）\n已中止，本机未做任何改动。"
        )
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    out = [f"通道: {raw}"]
    if raw == "release":
        return _update_from_release(out, token)
    return _update_from_develop(out, token)

def match_command(content, ctx):
    """人发 IM 的命令总入口：/sys shell + /sethome + /update + /status。

    全部不进 LLM；除 /status 的只读性外，均需当前 profile 开放 allow_shell。
    返回结果文本；非命令消息返回 None（走聊天）。
    模型侧 observe/运维提议走原生 Function calling，不在这里解析。
    """
    content = (content or "").strip()
    if content.startswith(COMMAND_PREFIX):
        return match_shell(content, ctx)

    known = OP_COMMANDS
    if not any(content == k or content.startswith(k + " ") for k in known):
        return None
    if not ctx.get("allow_shell"):
        return "运维命令未在此渠道开放（仅个人助理开放，对外渠道一律关闭）。"
    if not _sys_allowed(ctx):
        return _deny_message()
    if content == "/sethome":
        return cmd_sethome(ctx)
    if content == "/update":
        return cmd_update(ctx.get("cfg"))
    if content == "/status":
        return cmd_status(ctx)
    return None