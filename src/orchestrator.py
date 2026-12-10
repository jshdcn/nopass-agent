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
  存储  NOPASS_STORE=<模块名>     模块需提供 open_store()，返回对象含 append/history/seen
                              未配置或加载失败则用进程内存（默认）
  扩展  NOPASS_EXTENSION=<模块名> 模块需提供 handle(content, ctx) -> 动作列表或 None，
                              以及可选 context(key, ctx) -> 追加进 system prompt 的文本

出口只有两种：整条回复就是命令 → 确认卡片；其余 → 裸聊文本。
接入层自报支持确认卡片才发卡片；不支持的渠道不发确认件，也不附任何命令注解。

执行原语（调模型、跑 shell、读写 home）在 nopass_agent 里，本层只管决策。
"""
import glob
import json
import os
import re
import subprocess
import threading
import time
import uuid

from nopass_agent import (
    HOME_FILE,
    build_system_prompt,
    chat,
    _load_home,
    _run_cmd,
    _sys_shell,
)

COMMAND_PREFIX = "/sys"
# 与 match_command 共用一张表：/sys 带参数，其余是无参运维命令。
OP_COMMANDS = ("/sethome", "/update", "/status")
HEARTBEAT_SEC = 20      # 长命令进度回报间隔
PENDING_TTL = 600       # 待确认命令的有效期
PENDING_LIMIT = 64      # 未点掉的条数上限

UPDATE_DIR = "/var/lib/nopass-agent/repo"
DEB_OUT = "/var/lib/nopass-agent/debs"
DEB_PKGS = (
    "python3-nopass-agent",
    "python3-nopass-agent-connector-wecom",
    "python3-nopass-agent-connector-dingtalk",
    "python3-nopass-agent-connector-feishu",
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

    _index: 入站消息 ID → 文本，供 reply 引用按 ID 反查。独立于滚动历史，
    避免被历史截断清掉；带 TTL 与条数上限，不永久累积。
    """

    name = "memory"

    def __init__(self, max_turns=20, seen_ttl=600, index_ttl=1800, index_limit=512):
        self._dialogue = {}
        self._seen = {}
        self._index = {}
        self._max_turns = max_turns
        self._seen_ttl = seen_ttl
        self._index_ttl = index_ttl
        self._index_limit = index_limit

    def append(self, key, role, content):
        turns = self._dialogue.setdefault(key, [])
        turns.append({"role": role, "content": content})
        if len(turns) > self._max_turns * 2:
            del turns[:len(turns) - self._max_turns * 2]

    def history(self, key):
        return [dict(m) for m in self._dialogue.get(key, [])]

    def remember(self, key, msg_id, content):
        """登记一条入站消息，供后续 reply 引用按 ID 反查。"""
        msg_id = (msg_id or "").strip()
        content = (content or "").strip()
        if not msg_id or not content:
            return
        self._prune_index()
        self._index[(key, msg_id)] = {"content": content, "ts": time.time()}
        # 超上限时只保留最新 N 条，淘汰最旧
        while len(self._index) > self._index_limit:
            oldest = min(self._index, key=lambda k: self._index[k]["ts"])
            self._index.pop(oldest, None)

    def recall(self, key, msg_id):
        """按 ID 回查本地索引；未命中返回 None。"""
        msg_id = (msg_id or "").strip()
        if not msg_id:
            return None
        item = self._index.get((key, msg_id))
        if item is None:
            return None
        if time.time() - item["ts"] > self._index_ttl:
            self._index.pop((key, msg_id), None)
            return None
        return item["content"]

    def _prune_index(self):
        now = time.time()
        expired = [k for k, v in self._index.items() if now - v["ts"] > self._index_ttl]
        for k in expired:
            self._index.pop(k, None)

    def seen(self, token):
        """首次见到返回 False，重复投递返回 True。"""
        now = time.time()
        if len(self._seen) > 1024:
            self._seen = {k: v for k, v in self._seen.items() if now - v < self._seen_ttl}
        if token in self._seen and now - self._seen[token] < self._seen_ttl:
            return True
        self._seen[token] = now
        return False


_STORE = None


def store():
    """惰性打开：adapter 是先 import 后 load_dotenv，配置要等真正用到时再读。"""
    global _STORE
    if _STORE is None:
        _STORE = _open_store()
    return _STORE


def _remember(key, msg_id, content):
    """外部后端未实现 remember/recall 时，索引能力降级为空操作。"""
    backend = store()
    remember = getattr(backend, "remember", None)
    if callable(remember):
        remember(key, msg_id, content)


def _recall(key, msg_id):
    backend = store()
    recall = getattr(backend, "recall", None)
    if callable(recall):
        return recall(key, msg_id)
    return None


def _open_store():
    name = (os.getenv("NOPASS_STORE") or "").strip()
    if not name:
        return MemoryStore()
    try:
        module = __import__(name, fromlist=["open_store"])
        impl = module.open_store()
        for method in ("append", "history", "seen"):
            if not callable(getattr(impl, method, None)):
                raise TypeError(f"缺少方法 {method}()")
        print(f"[编排层] 已挂载存储：{name}", flush=True)
        return impl
    except Exception as exc:
        print(f"[编排层] 存储 {name} 不可用，回退内存：{exc}", flush=True)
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
                print(f"[编排层] 已挂载扩展：{name}", flush=True)
            except Exception as exc:
                print(f"[编排层] 扩展 {name} 不可用，按无扩展运行：{exc}", flush=True)
    return _EXT


# ---------------------------------------------------------------- 入口


def _session_key(ctx):
    return f"{ctx.get('channel') or 'local'}:{ctx.get('chat_id') or 'local'}"


REF_MAX_CHARS = 2000    # 引用正文回灌模型的截断长度


def _referenced_text(ctx, key):
    """取出被引用消息的本地留存正文；拿不到返回 None。

    adapter 可在 ctx 里带 reply_text（事件报文内嵌的引用正文）、reply_id
    （被引用消息 ID）。优先用内嵌正文；否则按 ID 在本地索引反查。
    不做任何远端回捞。
    """
    reply_text = (ctx.get("reply_text") or "").strip()
    if reply_text:
        return reply_text
    return _recall(key, ctx.get("reply_id"))


def _compose_user_message(content, ctx, key):
    """把本轮用户消息与引用上下文拼成一条喂给模型的文本。

    引用属旁白上下文，不伪装成新发言；本地未命中时降级为说明，不猜内容。
    """
    ref = _referenced_text(ctx, key)
    if ref is None:
        reply_id = (ctx.get("reply_id") or "").strip()
        if reply_id:
            return f"{content}\n\n【引用消息】你回复了一条更早的消息（ID: {reply_id}），本地未留存其原文。"
        return content
    if len(ref) > REF_MAX_CHARS:
        ref = ref[:REF_MAX_CHARS] + "…（引用内容已截断）"
    return f"【引用消息】\n{ref}\n——\n{content}"


def _system_prompt(key, ctx):
    prompt = build_system_prompt(
        agent_name=(os.getenv("AI_NAME") or "").strip() or None,
        channel=ctx.get("channel"),
        sender=ctx.get("sender"),
    )
    ext = extension()
    hook = getattr(ext, "context", None) if ext is not None else None
    if callable(hook):
        try:
            extra = hook(key, ctx)
        except Exception as exc:
            print(f"[编排层] 扩展 context() 异常：{exc}", flush=True)
            extra = ""
        if extra:
            prompt = prompt + "\n\n" + str(extra)
    return prompt


def respond(content, ctx):
    """被动回复。返回动作列表；空列表表示本层决定什么都不发。"""
    content = (content or "").strip()
    if not content:
        return []
    key = _session_key(ctx)

    event_id = ctx.get("event_id")
    if event_id and store().seen(f"{key}:{event_id}"):
        return []

    # 入站即登记进引用索引：命令直达、扩展拦截、普通聊天都可被后续 reply 反查。
    _remember(key, event_id, content)

    command_out = match_command(content, ctx)
    if command_out is not None:
        return [text(command_out)]

    ext = extension()
    handler = getattr(ext, "handle", None) if ext is not None else None
    if callable(handler):
        try:
            acted = handler(content, ctx)
        except Exception as exc:
            print(f"[编排层] 扩展 handle() 异常：{exc}", flush=True)
            acted = None
        if acted:
            return list(acted)

    user_message = _compose_user_message(content, ctx, key)
    messages = [{"role": "system", "content": _system_prompt(key, ctx)}]
    messages.extend(store().history(key))
    messages.append({"role": "user", "content": user_message})
    out = chat(messages, ctx["cfg"], ctx.get("mock", False))
    _append_history(key, "user", user_message)
    _append_history(key, "assistant", out)

    proposed = _proposed_command(out)
    if proposed and ctx.get("confirm_supported"):
        return [confirm(_pend(proposed, ctx), proposed)]

    # 非命令的普通聊天，原样发出；命令在不支持确认件的渠道不附注解、不降级成文本。
    return [text(out)]


def push(prompt, cfg, agent_name=""):
    """主动推送：单轮，不读写会话历史。"""
    messages = [
        {
            "role": "system",
            "content": build_system_prompt(agent_name=agent_name, channel="定时任务"),
        },
        {"role": "user", "content": prompt},
    ]
    return [text(chat(messages, cfg, False))]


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
    """登记一条待确认命令，返回取件 id。只应在能力检查通过后调用。"""
    with _PENDING_LOCK:
        _prune_pending()
        pid = uuid.uuid4().hex[:8]
        _PENDING[pid] = (
            cmd, time.time(), ctx.get("channel", ""),
            ctx.get("chat_id", ""), ctx.get("sender", ""),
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
        print(f"[编排层] 会话历史回写失败: {exc}", flush=True)


def on_choice(ctx, choice_id, accept=True):
    """按钮回传。只执行本会话登记过的那条命令，不接受任何渠道回传的命令正文。"""
    with _PENDING_LOCK:
        item = _PENDING.pop(choice_id, None)
    if item is None or not accept:
        return []
    cmd, ts, channel, chat_id, sender = item
    if time.time() - ts > PENDING_TTL:
        return []
    if (channel, chat_id) != (ctx.get("channel", ""), ctx.get("chat_id", "")):
        print("[编排层] 丢弃跨会话的确认请求", flush=True)
        return []
    if sender and ctx.get("sender") and sender != ctx.get("sender"):
        print("[编排层] 丢弃他人代点的确认请求", flush=True)
        return []
    # 走 match_shell 而不是直接跑 shell：确认件不能绕过授权与渠道开关
    result = match_shell(cmd, ctx) or ""
    # 命令与结果回写历史：命令记为 user（旁白前缀），结果记为 assistant 旁白，
    # 避免中段 system 角色被非首位 system 透传的供应商拒掉；当下不再额外调模型。
    _append_history(key=_session_key(ctx), role="user", content=f"【已执行命令】{cmd}")
    _append_history(key=_session_key(ctx), role="assistant", content=f"【命令执行结果】{result}")
    return [text(result)]


_FENCE_WHOLE = re.compile(r"```[ \t]*[\w+-]*[ \t]*\n(.*?)\n?```", re.S)
_CMD_LINE = re.compile(
    r"^(?:" + "|".join(re.escape(c) for c in (COMMAND_PREFIX,) + OP_COMMANDS) + r")(?:\s|$)"
)


def _proposed_command(out):
    """整条回复就是命令时返回命令文本，否则空串。

    认两种形态：整条是裸命令（可多行）、整条被一个代码块包裹（块内全是命令）。
    真正的判断依据是「整条」，不是「以什么开头」——夹杂解释文字的不算提议。
    """
    text = (out or "").strip()
    if not text:
        return ""
    m = _FENCE_WHOLE.fullmatch(text)
    body = m.group(1).strip() if m else text
    lines = [l.strip() for l in body.splitlines() if l.strip()]
    if not lines or not all(_CMD_LINE.match(l) for l in lines):
        return ""
    if all(l == COMMAND_PREFIX for l in lines):
        return ""       # 只写了 /sys 没跟命令，不算提议
    return "\n".join(lines)


# ---------------------------------------------------------------- 执行


def _exec_shell(cmd, ctx):
    """执行 /sys 命令。长命令每 HEARTBEAT_SEC 秒回报一次，文案不含命令内容。"""
    notify = ctx.get("notify")
    if not callable(notify):
        return _sys_shell(cmd, ctx)
    stop = threading.Event()
    started = time.time()

    def tick():
        while not stop.wait(HEARTBEAT_SEC):
            try:
                notify(f"仍在执行，已 {int(time.time() - started)} 秒")
            except Exception as exc:
                print(f"[编排层] 进度回报失败：{exc}", flush=True)

    worker = threading.Thread(target=tick, daemon=True)
    worker.start()
    try:
        return _sys_shell(cmd, ctx)
    finally:
        stop.set()


# ---------------------------------------------------------------- 授权


def _sys_allowed(ctx):
    """命令通道授权：本机交互模式天然可信；其余按白名单校验。

    每次执行前重读 /etc/nopass-agent/env（override 刷新进程环境），
    改配置文件立即生效，无需重启服务。
    """
    if ctx.get("local_trust"):
        return True
    try:
        from dotenv import load_dotenv
        load_dotenv("/etc/nopass-agent/env", override=True)
    except Exception:
        pass
    for name in ("AGENT_SYS_ALLOWED_USERS", "AGENT_CRON_ALLOWED_USERS"):
        allowed = [u.strip() for u in os.getenv(name, "").split(",") if u.strip()]
        if allowed:
            return (ctx.get("sender") or "") in allowed
    return False


def _deny_message():
    return (
        "命令通道需要授权。请管理员在 /etc/nopass-agent/env 配置：\n"
        "AGENT_SYS_ALLOWED_USERS=<你的用户ID，多个用逗号分隔>\n"
        "每次执行实时读取，改完即生效。"
    )


# ---------------------------------------------------------------- 命令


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
    """把当前会话登记为推送/运维主渠道。"""
    chat_id = ctx.get("chat_id", "")
    if not chat_id:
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
                     ("飞书", "nopass-agent-feishu")):
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True)
        lines.append(f"- {cn}服务: {r.stdout.strip()}")
    r = subprocess.run(
        ["dpkg-query", "-W", "-f=${Version}", "python3-nopass-agent"],
        capture_output=True, text=True,
    )
    lines.append(f"- 主体 deb 版本: {r.stdout.strip()}")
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

    r = subprocess.run(["df", "-h", "/"], capture_output=True, text=True)
    lines.append("- 磁盘: " + r.stdout.strip().splitlines()[-1])
    r = subprocess.run(["free", "-m"], capture_output=True, text=True)
    mem = [l for l in r.stdout.splitlines() if l.startswith("Mem")]
    if mem:
        parts = mem[0].split()
        lines.append(f"- 内存: 已用 {parts[2]}M / 可用 {parts[6]}M")
    return "\n".join(lines)


def _missing_debs():
    """打包后核对四包是否齐全，返回缺失的包名列表。"""
    found = [os.path.basename(p) for p in glob.glob(os.path.join(DEB_OUT, "*.deb"))]
    return [n for n in DEB_PKGS if not any(f.startswith(n + "_") for f in found)]


def cmd_update():
    """从 GitHub 拉最新代码 -> 重打 deb -> 安装 -> 延迟重启（让回复先送达）。"""
    out = []
    # nopass-agent 已是公开仓库，默认匿名 HTTPS 即可 clone / pull；只有配置了
    # GITHUB_TOKEN 才带凭据（留作切回私有仓库的开关），不再强制要求 token。
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    repo_url = "https://github.com/jshdcn/nopass-agent.git"
    if token:
        repo_url = f"https://x-access-token:{token}@github.com/jshdcn/nopass-agent.git"
    if not os.path.isdir(f"{UPDATE_DIR}/.git"):
        r = _run_cmd(f"git clone --depth 1 --single-branch {repo_url} {UPDATE_DIR}",
                     timeout=600)
        if r.returncode != 0:
            return "clone 失败：\n" + (r.stderr or r.stdout)[-800:]
        out.append("已 clone 最新仓库")
    else:
        # 旧包 clone 时可能把过期 PAT 内嵌进 origin URL，pull 会直接 401/403；
        # 每次更新前按当前策略重设 origin，避免卡在旧凭据上。
        _run_cmd(f"git -C {UPDATE_DIR} remote set-url origin {repo_url}", timeout=60)
        r = _run_cmd(f"git -C {UPDATE_DIR} pull --ff-only")
        if r.returncode != 0:
            return "pull 失败：\n" + (r.stderr or r.stdout)[-800:]
        out.append("git pull: " + (r.stdout.strip() or "已是最新"))

    # 只打包、不安装，用退出码判定，不再 grep 人类可读输出。
    os.makedirs(DEB_OUT, exist_ok=True)
    r = _run_cmd(
        f"NOPASS_SRC={UPDATE_DIR}/src NOPASS_OUT={DEB_OUT} "
        f"/usr/bin/python3 {UPDATE_DIR}/packaging/build_debs.py",
        timeout=900,
    )
    if r.returncode != 0:
        return "打包失败：\n" + (r.stderr or r.stdout)[-800:]
    missing = _missing_debs()
    if missing:
        return "打包不完整，缺少：" + "、".join(missing) + "\n" + (r.stdout or "")[-400:]
    debs = sorted(glob.glob(os.path.join(DEB_OUT, "*.deb")))
    out.append(f"已生成 {len(debs)} 个包")

    # 版本号写死 0.1.0-1：同名同版本 apt 会判为「已是最新」直接跳过，
    # 必须 --reinstall，否则 /update 报成功但机器上什么都没换。
    r = _run_cmd(
        "sudo apt-get install -y --reinstall --no-install-recommends "
        + " ".join(debs),
        timeout=600,
    )
    if r.returncode != 0:
        return "安装失败：\n" + (r.stderr or r.stdout)[-800:]
    out.append(f"已安装 {len(debs)} 个包")

    # 关键：restart 会杀掉正在处理本命令的服务进程，必须延迟异步执行，
    # 让本条回复先送达，5 秒后服务再重启。
    _run_cmd("(sleep 5 && sudo systemctl daemon-reload && sudo systemctl restart "
             "nopass-agent nopass-agent-dingtalk nopass-agent-feishu) >/dev/null 2>&1 &")
    out.append("服务将在 5 秒后重启（本条消息先送达）")
    return "\n".join(out)


def match_command(content, ctx):
    """命令总入口：/sys shell + /sethome + /update + /status。

    全部不进 LLM；除 /status 的只读性外，均需渠道开放（allow_shell）且
    发送者在白名单。返回结果文本；非命令消息返回 None（走聊天）。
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
        return cmd_update()
    if content == "/status":
        return cmd_status(ctx)
    return None