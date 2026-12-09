#!/usr/bin/env python3
"""编排层：决定说什么。

只产出渠道中立的动作，不认识任何渠道的报文结构。
接入层负责把动作变成按钮/文字/卡片，并执行发送。

动作：
  {"type": "text", "text": "..."}
  {"type": "menu", "options": [{"id": "...", "label": "..."}]}

菜单只带 id 与文案；按钮长什么样、点了之后回传什么，都是接入层的事。
接入层把点击归一化成 {"type": "choice", "id": "..."} 再送回来。

命令路由也在这里：/sys、/sethome、/status、/update 全部不进模型。
执行原语（调模型 chat、跑 shell、读写 home）在 personal_agent 里，本层只管决策。
"""
import glob
import json
import os
import subprocess
import time

from personal_agent import (
    CHANNEL_KEYS,
    HOME_FILE,
    build_system_prompt,
    chat,
    _load_home,
    _run_cmd,
    _sys_shell,
)

COMMAND_PREFIX = "/sys"

UPDATE_DIR = "/var/lib/personal-agent/repo"
DEB_OUT = "/var/lib/personal-agent/debs"
DEB_PKGS = (
    "python3-personal-agent",
    "python3-personal-agent-connector-wecom",
    "python3-personal-agent-connector-dingtalk",
    "python3-personal-agent-connector-feishu",
)


# ---------------------------------------------------------------- 动作


def text(content):
    return {"type": "text", "text": content}


def menu(options):
    """options: [{"id": ..., "label": ...}]"""
    return {"type": "menu", "options": list(options)}


def texts(actions):
    """接入层的便利函数：把一批 text 动作合成一条消息。"""
    return "\n".join(a["text"] for a in actions if a.get("type") == "text")


# ---------------------------------------------------------------- 入口


def respond(content, ctx, history=None):
    """被动回复：命令优先，其次聊天。返回动作列表。

    history 由接入层持有（会话存储是它的事），这里只往里追加。
    命令命中时不动 history——那不是对话。
    """
    command_out = match_command(content, ctx)
    if command_out is not None:
        return [text(command_out)]

    messages = history if history is not None else []
    if not messages:
        messages.append({
            "role": "system",
            "content": build_system_prompt(channel=ctx.get("channel")),
        })
    messages.append({"role": "user", "content": content})
    out = chat(messages, ctx["cfg"], ctx.get("mock", False))
    messages.append({"role": "assistant", "content": out})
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


# ---------------------------------------------------------------- 授权


def _sys_allowed(ctx):
    """命令通道授权：本机交互模式天然可信；其余按白名单校验。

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


def _deny_message():
    return (
        "命令通道需要授权。请管理员在 /etc/personal-agent/env 配置：\n"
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
        return "用法：/sys <shell 命令>。定时任务见 /status 与 /etc/cron.d/personal-agent-*。"
    return _sys_shell(cmd, ctx)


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


def match_command(content, ctx):
    """命令总入口：/sys shell + /sethome + /update + /status。

    全部不进 LLM；除 /status 的只读性外，均需渠道开放（allow_shell）且
    发送者在白名单。返回结果文本；非命令消息返回 None（走聊天）。
    """
    content = (content or "").strip()
    if content.startswith(COMMAND_PREFIX):
        return match_shell(content, ctx)

    known = ("/sethome", "/update", "/status")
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
        return cmd_status()
    return None