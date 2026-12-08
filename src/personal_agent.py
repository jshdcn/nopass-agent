#!/usr/bin/env python3
"""个人 Agent：通用聊天 + /sys 带外 shell 通道。

设计（2026-12-07 定稿，取代旧版自造 DSL）：

  聊天：  用户输入 -> LLM -> 文本回复。LLM 零工具零执行能力。（可改不可用）

  /sys：  用户消息以 "/sys " 开头 -> 接入层剥掉前缀 -> 以服务运行身份
          (ubuntu，sudo 可用) 执行剩余部分的 shell 命令 -> 输出回显聊天。
          等价于一个简化版 ssh：命令的每个字都由用户本人输入或复制发送，
          作者、审批者、执行者三者同一，不设审批流。

  边界：  仅个人助理渠道开放（ctx["allow_shell"]=True）；wxbot 等对外渠道
          不开放。按 sender 白名单 AGENT_SYS_ALLOWED_USERS 硬编码校验，
          白名单外一律拒绝。

  定时任务：调度全交给系统 cron（/etc/cron.d/personal-agent-<名>），提示词存
  /var/lib/personal-agent/jobs/<名>.txt，执行器是 /usr/bin/pa-run。
  本文件不解析 cron 表达式、不存任务、不做增删改。

用法：
  python3 personal_agent.py --mock
  printf '你好\n/sys df -h\n' | python3 personal_agent.py --mock
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

import requests

from config import load_config

CHAT_SYSTEM_PROMPT = (
    "你是一个自然、友好、简洁的通用聊天助手。\n"
    "你有一个 /sys 带外命令通道：当用户需要执行服务器操作（查状态、看日志、"
    "管理定时任务等）时，生成完整的 /sys 命令让用户复制发送，系统会以用户身份"
    "执行并回显输出：\n"
    "- /sys <任意 shell 命令>   如 /sys df -h、/sys systemctl status personal-agent\n"
    "- 定时任务直接用系统 cron，没有专用子命令：提示词写到 "
    "/var/lib/personal-agent/jobs/<名>.txt，调度写成一行到 "
    "/etc/cron.d/personal-agent-<名>（格式：分 时 日 月 周 ubuntu /usr/bin/pa-run <名> "
    ">> /var/lib/personal-agent/cron.log 2>&1），删任务就是删这个文件\n"
    "- /sethome       把当前会话设为推送/运维主渠道\n"
    "- /update        从 GitHub 拉最新代码，重打包 deb 并安装\n"
    "- /status        查看服务运行状态\n"
    "生成规则：任务名只用小写字母、数字、连字符（cron.d 会忽略含点号的文件名）；"
    "cron 表达式标准 5 段；不编造命令；结果推送到用户发送命令的那个会话。"
)

COMMAND_PREFIX = "/sys"
SYS_TIMEOUT = 60
SYS_MAX_OUTPUT = 4096
SYS_CWD = "/opt/personal-agent"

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


def _sys_allowed(ctx):
    """/sys 授权：本机交互模式天然可信；其余按白名单校验。

    每次执行前重读 /etc/personal-agent/env（override 刷新进程环境），
    改配置文件立即生效，无需重启服务。
    """
    if ctx.get("local_trust"):
        return True
    try:
        from dotenv import load_dotenv
        load_dotenv("/etc/personal-agent/env", override=True)
    except Exception:
        pass
    for name in ("AGENT_SYS_ALLOWED_USERS", "AGENT_CRON_ALLOWED_USERS"):
        allowed = [u.strip() for u in os.getenv(name, "").split(",") if u.strip()]
        if allowed:
            return (ctx.get("sender") or "") in allowed
    return False


def _sys_shell(cmd, ctx):
    """以服务运行身份执行 shell，超时/截断/stdin 关闭三道护栏。"""
    env = dict(os.environ)
    # 会话上下文注入：/sys 里执行的脚本可据此知道"当前是哪个渠道、哪个会话"
    channel_key = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
    env["PA_CHANNEL"] = channel_key
    env["PA_CHAT_ID"] = ctx.get("chat_id", "")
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
        out = out[:SYS_MAX_OUTPUT] + f"\n…（输出超过 {SYS_MAX_OUTPUT} 字节，已截断）"
    if r.returncode != 0:
        out += f"\n[exit={r.returncode}]"
    return out


def match_super_command(text, ctx):
    """/sys 通道。返回执行结果文本；非 /sys 消息返回 None（走聊天）。"""
    text = (text or "").strip()
    if not text.startswith(COMMAND_PREFIX):
        return None
    if not ctx.get("allow_shell"):
        return "/sys 命令通道未在此渠道开放（仅个人助理开放，对外渠道一律关闭）。"
    if not _sys_allowed(ctx):
        return (
            "命令通道需要授权。请管理员在 /etc/personal-agent/env 配置：\n"
            "AGENT_SYS_ALLOWED_USERS=<你的用户ID，多个用逗号分隔>\n"
            "每次执行实时读取，改完即生效。"
        )
    cmd = text[len(COMMAND_PREFIX):].strip()
    if not cmd:
        return "用法：/sys <shell 命令>。定时任务见 /status 与 /etc/cron.d/personal-agent-*。"
    return _sys_shell(cmd, ctx)


# ---------------- 接入层命令（/sethome /update /status）----------------

HOME_FILE = "/var/lib/personal-agent/home.json"
UPDATE_DIR = "/var/lib/personal-agent/repo"
DEB_OUT = "/var/lib/personal-agent/debs"
DEB_PKGS = (
    "python3-personal-agent",
    "python3-personal-agent-connector-wecom",
    "python3-personal-agent-connector-dingtalk",
    "python3-personal-agent-connector-feishu",
)


def _load_home():
    try:
        with open(HOME_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


def cmd_sethome(ctx):
    """把当前会话登记为推送/运维主渠道。"""
    chat_id = ctx.get("chat_id", "")
    if not chat_id:
        return "拿不到当前会话 ID，无法设置主渠道。"
    name = ctx.get("channel", "飞书")
    key = CHANNEL_KEYS.get(name, "feishu")
    os.makedirs(os.path.dirname(HOME_FILE), exist_ok=True)
    import json as _json
    with open(HOME_FILE, "w") as fh:
        _json.dump(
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


def cmd_status():
    lines = ["【运行状态】"]
    for cn, name in (("企微", "personal-agent"), ("钉钉", "personal-agent-dingtalk"),
                     ("飞书", "personal-agent-feishu")):
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True)
        lines.append(f"- {cn}服务: {r.stdout.strip()}")
    r = subprocess.run(
        ["dpkg-query", "-W", "-f=${Version}", "python3-personal-agent"],
        capture_output=True, text=True,
    )
    lines.append(f"- 主体 deb 版本: {r.stdout.strip()}")
    home = _load_home()
    if home:
        lines.append(f"- 主渠道: {home.get('name')}（设置于 {home.get('set_at')}）")
    else:
        lines.append("- 主渠道: 未设置（发 /sethome 登记当前会话）")
    jobs = glob.glob("/etc/cron.d/personal-agent-*")
    lines.append(f"- 定时任务: {len(jobs)} 个（/etc/cron.d）")
    r = subprocess.run(["df", "-h", "/"], capture_output=True, text=True)
    lines.append("- 磁盘: " + r.stdout.strip().splitlines()[-1])
    r = subprocess.run(["free", "-m"], capture_output=True, text=True)
    mem = [l for l in r.stdout.splitlines() if l.startswith("Mem")]
    if mem:
        parts = mem[0].split()
        lines.append(f"- 内存: 已用 {parts[2]}M / 可用 {parts[6]}M")
    return "\n".join(lines)


def _run_cmd(cmd, timeout=300):
    return subprocess.run(
        cmd, shell=True, capture_output=True, text=True,
        timeout=timeout, stdin=subprocess.DEVNULL, cwd=SYS_CWD,
    )


def _missing_debs():
    """打包后核对四包是否齐全，返回缺失的包名列表。"""
    found = [os.path.basename(p) for p in glob.glob(os.path.join(DEB_OUT, "*.deb"))]
    return [n for n in DEB_PKGS if not any(f.startswith(n + "_") for f in found)]


def cmd_update():
    """从 GitHub 拉最新代码 -> 重打 deb -> 安装 -> 延迟重启（让回复先送达）。"""
    out = []
    if not os.path.isdir(f"{UPDATE_DIR}/.git"):
        token = os.getenv("GITHUB_TOKEN", "")
        if not token:
            return (
                "首次 /update 需要仓库凭据。请在 /etc/personal-agent/env 配置：\n"
                "GITHUB_TOKEN=<GitHub PAT，需可读 jshdcn/RiskAgent>\n"
                "之后重新发 /update 即可自动 clone → 打包 → 安装。"
            )
        r = _run_cmd(f"git clone --depth 1 --single-branch "
                     f"https://x-access-token:{token}@github.com/jshdcn/RiskAgent.git {UPDATE_DIR}",
                     timeout=600)
        if r.returncode != 0:
            return "clone 失败：\n" + (r.stderr or r.stdout)[-800:]
        out.append("已 clone 最新仓库")
    else:
        r = _run_cmd(f"git -C {UPDATE_DIR} pull --ff-only")
        if r.returncode != 0:
            return "pull 失败：\n" + (r.stderr or r.stdout)[-800:]
        out.append("git pull: " + (r.stdout.strip() or "已是最新"))

    # 只打包、不安装，用退出码判定，不再 grep 人类可读输出。
    os.makedirs(DEB_OUT, exist_ok=True)
    r = _run_cmd(
        f"PA_SRC={UPDATE_DIR}/personal-agent/src PA_OUT={DEB_OUT} "
        f"/usr/bin/python3 {UPDATE_DIR}/personal-agent/packaging/build_debs.py",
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
             "personal-agent personal-agent-dingtalk personal-agent-feishu) >/dev/null 2>&1 &")
    out.append("服务将在 5 秒后重启（本条消息先送达）")
    return "\n".join(out)


def match_command(text, ctx):
    """运维命令统一入口：/sys shell + /sethome + /update + /status。

    全部不进 LLM；除 /status 的只读性外，均需渠道开放（allow_shell）且
    发送者在白名单。返回结果文本；非命令消息返回 None（走聊天）。
    """
    text = (text or "").strip()
    if text.startswith(COMMAND_PREFIX):
        return match_super_command(text, ctx)

    known = ("/sethome", "/update", "/status")
    if not any(text == k or text.startswith(k + " ") for k in known):
        return None
    if not ctx.get("allow_shell"):
        return "运维命令未在此渠道开放（仅个人助理开放，对外渠道一律关闭）。"
    if not _sys_allowed(ctx):
        return (
            "命令通道需要授权。请管理员在 /etc/personal-agent/env 配置：\n"
            "AGENT_SYS_ALLOWED_USERS=<你的用户ID，多个用逗号分隔>"
        )
    if text == "/sethome":
        return cmd_sethome(ctx)
    if text == "/update":
        return cmd_update()
    if text == "/status":
        return cmd_status()
    return None


# ---------------- 聊天通道（只有文本，无工具）----------------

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


def main():
    mock = "--mock" in sys.argv
    cfg = load_config()
    # 本机交互模式：终端里的人就是服务器本人，/sys 免白名单
    ctx = {"cfg": cfg, "mock": mock, "allow_shell": True, "local_trust": True}

    history = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]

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

        # 关键顺序：/sys 命令绝不进 LLM。
        out = match_super_command(text, ctx)
        if out is None:
            history.append({"role": "user", "content": text})
            out = chat(history, cfg, mock)
            history.append({"role": "assistant", "content": out})

        print("bot> " + out)


if __name__ == "__main__":
    main()