#!/usr/bin/env python3
"""个人 Agent：通用聊天 + 带外超级命令（硬编码，不进 LLM）。

两条通道严格分离，对应「可改不可用 / 可用不可改」：

  聊天：   用户输入 -> LLM -> 文本回复。
           LLM 侧不传任何 tools，既看不到命令，也没有执行能力。（可改不可用）

  超级命令：用户输入 /sys ... -> 入口硬编码匹配 -> 直接调 handler。
           完全不构造 LLM 请求，模型无从干预。（可用不可改）

安全要点：
- 命令只在【用户原始输入的开头】硬编码匹配；嵌在句子里的 "/sys deploy"
  或模型自己生成的命令文本，一律当普通文本，不会被执行。
- handler 表在代码里，LLM 上下文里没有它，prompt injection 改不到。
- deploy 等管理动作先做白名单校验，接通真实部署器前只打印将走的流程，不真执行。

用法：
  python3 personal_agent.py --mock          # 无 key 也能跑，验证骨架与命令通道
  python3 personal_agent.py                 # 真实 LLM（需 .env 配好 AI_*）
  printf '你好\n/sys help\n' | python3 personal_agent.py --mock   # 非交互测试
"""
import json
import os
import re
import sys
import time

import requests

import cron_store
from config import load_config

# 基础人设：只描述说话风格，不写任何品牌/名字/渠道（那些由 adapter 运行时注入）。
# /sys 口子写进提示词是为了让模型能"编命令给用户复制"——它生成的只是文本，
# 执行权仍在入口硬编码匹配（用户原文以 /sys 开头才执行），模型始终无执行能力。
CHAT_SYSTEM_PROMPT = (
    "你是一个自然、友好、简洁的通用聊天助手。\n"
    "你有一个 /sys 带外命令通道：当用户需要下列能力时，生成完整的命令文本让用户"
    "复制发送（由系统硬编码通道执行，不经过你）：\n"
    "- /sys help        查看命令列表\n"
    "- /sys status      查看运行状态\n"
    "- /sys cron list   列出定时任务\n"
    "- /sys cron add <名> <分 时 日 月 周> <提示词>   新增定时任务\n"
    "- /sys cron del <名>                            删除任务\n"
    "- /sys cron on|off <名>                         启用/停用任务\n"
    "- /sys cron run <名>                            立即试跑\n"
    "生成命令时：任务名不含空格；cron 表达式为标准 5 段（分 时 日 月 周）；"
    "结果会推送到用户发送命令的那个会话；不要编造列表之外的命令。"
)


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

COMMAND_PREFIX = "/sys"


# ---------------- 带外超级命令 handler（硬编码，不进 LLM）----------------

def cmd_help(args, ctx):
    lines = ["【超级命令｜带外通道，不经过模型】"]
    for name, (desc, _) in SUPER_COMMANDS.items():
        lines.append(f"  /sys {name:<8} {desc}")
    lines.append("格式：/sys <命令> [参数]；命令必须在消息开头。")
    return "\n".join(lines)


def cmd_status(args, ctx):
    cfg = ctx["cfg"]
    configured = [k for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL") if cfg.get(k)]
    chain = " → ".join(m or "未配置" for _, m, _ in _targets(cfg))
    lines = [
        "【运行状态】",
        f"- 通道：{'mock（本地回声）' if ctx['mock'] else '真实 LLM'}",
        f"- 模型链路：{chain}",
        f"- LLM 凭据：已配置 {len(configured)}/3 项（不显示明文）",
        f"- 工具暴露给 LLM：无（0 个）",
        f"- 带外命令数：{len(SUPER_COMMANDS)}（硬编码，模型不可见）",
    ]
    return "\n".join(lines)


# 部署 stub 阶段允许的包名白名单；接通真实部署器后由 CI 签名的 Release 决定，不接受任意参数。
DEPLOY_WHITELIST = ("wxbot", "rag-mcp")


def cmd_deploy(args, ctx):
    pkg = args.strip().split()[0] if args.strip() else ""
    if not pkg:
        return "用法：/sys deploy <包名>。可选：" + ", ".join(DEPLOY_WHITELIST)
    if pkg not in DEPLOY_WHITELIST:
        return f"拒绝：包「{pkg}」不在白名单。仅允许：{', '.join(DEPLOY_WHITELIST)}"
    # 真实架构：接入层 -> 部署器拉签名制品 -> GPG 验签 -> dpkg -i。
    # 部署器接通前只展示将走的流程，不执行任何安装。
    return (
        f"[stub] 已受理部署 {pkg}。\n"
        "将走带外流程：CI 签名制品 -> 接入层硬编码识别 -> 验签 -> sudo 安装。\n"
        "当前部署器未接通，不执行安装；Agent 不参与、也无 sudo 权限。"
    )


# ---------------- 定时任务（系统 crontab）----------------

AGENT_DIR = "/opt/personal-agent"
CRON_MARKER_PREFIX = "# pa-agent:"

CHANNEL_KEYS = {
    "飞书": "feishu",
    "企业微信": "wecom",
    "钉钉": "dingtalk",
}

CRON_HELP = (
    "【定时任务】调度由系统 crontab 负责（时区 CRON_TZ=Asia/Shanghai）\n"
    "  /sys cron list                                列出任务\n"
    "  /sys cron add <名> <分 时 日 月 周> <提示词>   新增（需授权）\n"
    "  /sys cron del <名>                            删除（需授权）\n"
    "  /sys cron on|off <名>                         启用/停用（需授权）\n"
    "  /sys cron run <名>                            立即试跑（结果只回当前会话）\n"
    "例：/sys cron add 早报 0 9 * * * 汇总今天反作弊行业的动态"
)


def _cron_allowed(ctx):
    allowed = [u.strip() for u in os.getenv("AGENT_CRON_ALLOWED_USERS", "").split(",") if u.strip()]
    return bool(allowed) and (ctx.get("sender") or "") in allowed


def _cron_denied():
    return (
        "定时任务管理需要授权。请由管理员在服务器 .env 里配置：\n"
        "AGENT_CRON_ALLOWED_USERS=<你的用户ID，多个用逗号分隔>"
    )


def _read_crontab():
    import subprocess
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _write_crontab(text):
    import subprocess
    subprocess.run(["crontab", "-"], input=text, text=True, check=True)


def _crontab_set(name, expr, enabled):
    """把任务同步进 crontab：启用则写入执行行，停用/删除则移除行。

    条目格式：
      <expr> /usr/bin/python3 .../cron_run.py <名> >> .../cron.log 2>&1  # pa-agent:<名>
    行尾 marker 用于按任务名精确增删；CRON_TZ 保证表达式按北京时间解析。
    """
    marker = f"{CRON_MARKER_PREFIX}{name}"
    lines = [l for l in _read_crontab().splitlines() if not l.rstrip().endswith(marker)]
    if enabled:
        cmd = (
            f"/usr/bin/python3 {AGENT_DIR}/cron_run.py {name} "
            f">> /var/lib/personal-agent/cron.log 2>&1"
        )
        lines.append(f"{expr} {cmd} {marker}")
    if not any(l.startswith("CRON_TZ=") for l in lines):
        lines.insert(0, "CRON_TZ=Asia/Shanghai")
    _write_crontab("\n".join(lines) + "\n")


def cmd_cron(args, ctx):
    """定时任务管理：调度交给系统 crontab，本命令只负责配置。

    权限模型：list/run 任何会话可用；add/del/on/off 需要在
    .env 的 AGENT_CRON_ALLOWED_USERS 白名单内（带外硬编码校验）。
    """
    sub = (args or "").strip()
    if not sub or sub.lower() in ("help", "?"):
        return CRON_HELP

    head = sub.split(None, 1)
    action = head[0].lower()
    rest = head[1] if len(head) > 1 else ""

    if action == "list":
        jobs = cron_store.list_all()
        if not jobs:
            return "暂无定时任务。"
        lines = ["【定时任务】"]
        for j in jobs:
            flag = "✓" if j["enabled"] else "✗"
            lines.append(
                f"{flag} {j['name']}  [{j['expr']}]  → {j['channel']}  上次 {j['last_run'] or '从未'}"
            )
            lines.append(f"   {j['prompt'][:50]}")
        lines.append("")
        lines.append("调度：系统 crontab（CRON_TZ=Asia/Shanghai）")
        return "\n".join(lines)

    if action == "run":
        name = rest.strip()
        job = {j["name"]: j for j in cron_store.list_all()}.get(name)
        if not job:
            return f"没有任务「{name}」。"
        history = [
            {"role": "system", "content": build_system_prompt(channel="定时任务")},
            {"role": "user", "content": job["prompt"]},
        ]
        return chat(history, ctx["cfg"], ctx["mock"])

    # 以下为写操作，需要白名单授权
    if not _cron_allowed(ctx):
        return _cron_denied()

    if action == "add":
        parts = rest.split(None, 7)
        if len(parts) < 7:
            return "格式：/sys cron add <名> <分 时 日 月 周> <提示词>\n" + CRON_HELP
        name, expr, prompt = parts[0], " ".join(parts[1:6]), parts[6].strip()
        if not name or " " in name:
            return "任务名不能为空，且不能含空格。"
        ok, err = cron_store.validate_expr(expr)
        if not ok:
            return f"cron 表达式非法：{err}"
        if not prompt:
            return "提示词不能为空。"
        chat_id = ctx.get("chat_id") or ""
        if not chat_id:
            return "拿不到当前会话 ID，无法确定推送目标。"
        channel = CHANNEL_KEYS.get(ctx.get("channel", ""), "feishu")
        if not cron_store.add(name, expr, prompt, channel, chat_id):
            return f"任务「{name}」已存在。先 /sys cron del {name}。"
        try:
            _crontab_set(name, expr, True)
        except Exception as exc:
            cron_store.remove(name)
            return f"写入 crontab 失败，已回滚：{exc}"
        return f"已添加：{name}  [{expr}]  到点推送当前会话。"

    if action in ("del", "delete", "rm"):
        name = rest.strip()
        if not name:
            return "用法：/sys cron del <名>"
        try:
            _crontab_set(name, "", False)
        except Exception as exc:
            return f"清理 crontab 失败：{exc}"
        cron_store.remove(name)
        return f"已删除：{name}"

    if action in ("on", "off", "enable", "disable"):
        name = rest.strip()
        if not name:
            return f"用法：/sys cron {action} <名>"
        job = {j["name"]: j for j in cron_store.list_all()}.get(name)
        if not job:
            return f"没有任务「{name}」。"
        want = action in ("on", "enable")
        cron_store.set_enabled(name, want)
        try:
            _crontab_set(name, job["expr"], want)
        except Exception as exc:
            return f"crontab 更新失败：{exc}"
        return f"{name} 已{'启用' if want else '停用'}。"

    return f"未知子命令：{action}\n" + CRON_HELP


SUPER_COMMANDS = {
    "help": ("列出超级命令", cmd_help),
    "status": ("查看自身状态（不显示密钥）", cmd_status),
    "deploy": ("部署白名单包（部署器未接通，不真执行）", cmd_deploy),
    "cron": ("配置定时任务（list/add/del/on/off/run）", cmd_cron),
}


def match_super_command(text, ctx):
    """入口硬编码识别。命中返回执行结果字符串；未命中返回 None。"""
    text = (text or "").strip()
    if not text.startswith(COMMAND_PREFIX):
        return None
    rest = text[len(COMMAND_PREFIX):].strip()
    parts = rest.split(None, 1)
    name = parts[0].lower() if parts else ""
    args = parts[1] if len(parts) > 1 else ""
    entry = SUPER_COMMANDS.get(name)
    if entry is None:
        return f"未知超级命令：{name or '(空)'}。输入 /sys help 查看列表。"
    return entry[1](args, ctx)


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
    ctx = {"cfg": cfg, "mock": mock}
    history = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]

    print("个人 Agent 已启动。输入 /sys help 查看超级命令；输入 quit 退出。")
    if mock:
        print("[mock 模式] 聊天用本地回声，命令通道为真实逻辑。")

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

        # 关键顺序：先硬编码匹配超级命令，命中就绝不进 LLM。
        out = match_super_command(text, ctx)
        if out is None:
            history.append({"role": "user", "content": text})
            out = chat(history, cfg, mock)
            history.append({"role": "assistant", "content": out})

        print("bot> " + out)


if __name__ == "__main__":
    main()
