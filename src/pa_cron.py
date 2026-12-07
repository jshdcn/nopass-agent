#!/usr/bin/env python3
"""pa-cron：personal-agent 定时任务 CLI。

由 /sys 通道或人工在服务器上调用（本 CLI 不做授权校验——/sys 接入层
已按 AGENT_SYS_ALLOWED_USERS 校验过 sender，本机人工调用视为本人）。

子命令：
  list                          列出任务
  add <名> <分 时 日 月 周> <提示词>   新增（写 DB + crontab，失败回滚）
  del <名>                      删除
  on|off <名>                   启用/停用
  run <名>                      立即试跑（结果打到 stdout，不推送）

调度由系统 crontab 负责（CRON_TZ=Asia/Shanghai），条目行尾带
"# pa-agent:<名>" marker 用于精确增删；执行器是 /opt/personal-agent/cron_run.py。
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, "/opt/personal-agent")

import cron_store

ENV_PATH = "/etc/personal-agent/env"
AGENT_DIR = "/opt/personal-agent"
CRON_MARKER_PREFIX = "# pa-agent:"
CRON_LOG = "/var/lib/personal-agent/cron.log"

CHANNEL_KEYS = {
    "飞书": "feishu",
    "企业微信": "wecom",
    "钉钉": "dingtalk",
}

HELP = (
    "用法: pa-cron <子命令>\n"
    "  list                                    列出任务\n"
    "  add <名> \"<分 时 日 月 周>\" <提示词>   新增（表达式必须加引号防 shell 展开）\n"
    "  del <名>                                删除\n"
    "  on|off <名>                             启用/停用\n"
    "  run <名>                                立即试跑（只在本会话回显）\n"
    "例: pa-cron add 早报 \"0 9 * * *\" 汇总今天反作弊行业动态"
)


def _read_crontab():
    import subprocess
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _write_crontab(text):
    import subprocess
    subprocess.run(["crontab", "-"], input=text, text=True, check=True)


def _crontab_set(name, expr, enabled):
    """同步任务进 crontab：启用写执行行，停用/删除移除行。"""
    marker = f"{CRON_MARKER_PREFIX}{name}"
    lines = [l for l in _read_crontab().splitlines() if not l.rstrip().endswith(marker)]
    if enabled:
        cmd = f"/usr/bin/python3 {AGENT_DIR}/cron_run.py {name} >> {CRON_LOG} 2>&1"
        lines.append(f"{expr} {cmd} {marker}")
    if not any(l.startswith("CRON_TZ=") for l in lines):
        lines.insert(0, "CRON_TZ=Asia/Shanghai")
    _write_crontab("\n".join(lines) + "\n")


def cmd_list():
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


def cmd_add(rest, channel, chat_id):
    parts = rest.split(None, 7)
    if len(parts) < 7:
        return "格式: pa-cron add <名> <分 时 日 月 周> <提示词>\n" + HELP
    name, expr, prompt = parts[0], " ".join(parts[1:6]), parts[6].strip()
    if not name or " " in name:
        return "任务名不能为空，且不能含空格。"
    ok, err = cron_store.validate_expr(expr)
    if not ok:
        return f"cron 表达式非法：{err}"
    if not prompt:
        return "提示词不能为空。"
    if not chat_id:
        return "缺少推送目标会话 ID。"
    if not cron_store.add(name, expr, prompt, channel, chat_id):
        return f"任务「{name}」已存在。先 pa-cron del {name}。"
    try:
        _crontab_set(name, expr, True)
    except Exception as exc:
        cron_store.remove(name)
        return f"写入 crontab 失败，已回滚：{exc}"
    return f"已添加：{name}  [{expr}]  到点推送当前会话。"


def cmd_del(name):
    if not name:
        return "用法: pa-cron del <名>"
    try:
        _crontab_set(name, "", False)
    except Exception as exc:
        return f"清理 crontab 失败：{exc}"
    cron_store.remove(name)
    return f"已删除：{name}"


def cmd_toggle(name, want):
    job = {j["name"]: j for j in cron_store.list_all()}.get(name)
    if not job:
        return f"没有任务「{name}」。"
    cron_store.set_enabled(name, want)
    try:
        _crontab_set(name, job["expr"], want)
    except Exception as exc:
        return f"crontab 更新失败：{exc}"
    return f"{name} 已{'启用' if want else '停用'}。"


def cmd_run(name):
    from dotenv import load_dotenv
    load_dotenv(ENV_PATH)
    from config import load_config
    from personal_agent import build_system_prompt, chat

    job = {j["name"]: j for j in cron_store.list_all()}.get(name)
    if not job:
        return f"没有任务「{name}」。"
    cfg = load_config()
    agent_name = os.getenv("AI_NAME", "").strip()
    history = [
        {
            "role": "system",
            "content": build_system_prompt(agent_name=agent_name, channel="定时任务"),
        },
        {"role": "user", "content": job["prompt"]},
    ]
    out = chat(history, cfg, False)
    cron_store.mark_run(name, datetime.now().strftime("%Y-%m-%d %H:%M"))
    return out


def main(argv):
    if not argv or argv[0] in ("help", "-h", "--help"):
        return HELP
    action = argv[0].lower()
    rest = " ".join(argv[1:]) if len(argv) > 1 else ""

    if action == "list":
        return cmd_list()
    if action == "add":
        channel = os.getenv("PA_CHANNEL", "feishu")
        chat_id = os.getenv("PA_CHAT_ID", "")
        return cmd_add(rest, channel, chat_id)
    if action in ("del", "delete", "rm"):
        return cmd_del(rest)
    if action in ("on", "off", "enable", "disable"):
        return cmd_toggle(rest, action in ("on", "enable"))
    if action == "run":
        return cmd_run(rest)
    return f"未知子命令：{action}\n" + HELP


if __name__ == "__main__":
    print(main(sys.argv[1:]))
