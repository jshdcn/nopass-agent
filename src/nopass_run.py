#!/usr/bin/env python3
"""定时任务执行器：cron 的入口，不属于任何一层。

调度完全交给系统 cron，本文件不解析 cron 表达式、不存任务、不做增删改。

  /etc/cron.d/nopass-agent-<名>   一行，即调度定义
  /var/lib/nopass-agent/jobs/<名>.txt   即提示词

cron 行示例（注意 cron.d 比用户 crontab 多一个 user 字段；NOPASS_PROFILE 必填）：
  CRON_TZ=Asia/Shanghai
  0 9 * * * ubuntu NOPASS_PROFILE=<名> /usr/bin/nopass-run morning >> /var/lib/nopass-agent/cron.log 2>&1

任务名只能用小写字母、数字、连字符：cron.d 会忽略含点号的文件名。

做的事只有三件：读提示词 -> 编排层产出动作 -> 接入层发出去。
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, "/opt/nopass-agent")

ENV_PATH = "/etc/nopass-agent/env"
JOBS_DIR = "/var/lib/nopass-agent/jobs"

import logx


def main(argv):
    logx.setup()
    if not logx.current_trace_id():
        logx.bind_trace(logx.new_trace_id())
    if not argv or argv[0] in ("-h", "--help"):
        logx.log_event(
            "job_run", result="usage_error", level="error",
            message="用法: NOPASS_PROFILE=<名> nopass-run <任务名>   （读 jobs/<任务名>.txt 作为提示词）")
        return 2
    name = argv[0].strip()
    job_file = os.path.join(JOBS_DIR, f"{name}.txt")
    try:
        with open(job_file, encoding="utf-8") as fh:
            prompt = fh.read().strip()
    except OSError as exc:
        logx.log_event("job_run", result="failed", reason="job_read_failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                       message=f"读不到任务文件 {job_file}：{exc}")
        return 2
    if not prompt:
        logx.log_event("job_run", result="failed", reason="job_empty", level="error",
                       message=f"任务文件为空：{job_file}")
        return 2

    from dotenv import load_dotenv
    load_dotenv(ENV_PATH)
    from config import load_profile_config
    from deliver import deliver
    from orchestrator import push, texts
    from nopass_agent import _load_home

    profile = (os.getenv("NOPASS_PROFILE") or "").strip()
    if not profile:
        logx.log_event(
            "job_run", result="failed", reason="profile_missing", level="error",
            message="缺少 NOPASS_PROFILE：请显式指定本次任务使用哪个 profile，"
                    "例如 NOPASS_PROFILE=<名> nopass-run <任务名>")
        return 2
    cfg = load_profile_config(profile)
    try:
        from plugin_runtime import start_plugin_runtime
        start_plugin_runtime()
    except Exception as exc:
        logx.log_event("plugin_lifecycle", phase="init", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                       message=f"[插件] 初始化失败：{exc}")
    actions = push(prompt, cfg, (cfg.get("AI_NAME") or "").strip(), profile=profile)
    out = texts(actions)

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    home = _load_home() or {}
    channel = home.get("channel") or ""
    chat_id = home.get("target_id") or home.get("chat_id") or ""
    if not (channel and chat_id):
        logx.log_event(
            "job_run", result="failed", reason="home_missing", level="warning",
            message=f"[{stamp}] {name}: 未设置主渠道（发 /sethome），结果仅落日志\n{out}")
        return 1

    ok, detail = deliver(channel, chat_id, out, bot_id=home.get("bot_id"))
    if ok:
        logx.log_event(
            "job_run", result="ok",
            message=f"[{stamp}] {name}: 已推送{home.get('name') or channel}")
        return 0
    logx.log_event(
        "job_run", result="failed", reason="push_failed", level="error",
        message=f"[{stamp}] {name}: 推送{home.get('name') or channel}失败：{detail}\n{out}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
