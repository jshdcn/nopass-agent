#!/usr/bin/env python3
"""定时任务执行器：读提示词 -> 喂 LLM -> 推送主渠道。

调度完全交给系统 cron，本文件不解析 cron 表达式、不存任务、不做增删改。

  /etc/cron.d/personal-agent-<名>   一行，即调度定义
  /var/lib/personal-agent/jobs/<名>.txt   即提示词

cron 行示例（注意 cron.d 比用户 crontab 多一个 user 字段）：
  CRON_TZ=Asia/Shanghai
  0 9 * * * ubuntu /usr/bin/pa-run morning >> /var/lib/personal-agent/cron.log 2>&1

任务名只能用小写字母、数字、连字符：cron.d 会忽略含点号的文件名。

推送统一走 deliver()，与各渠道 adapter 共用同一份实现，这里不另写发送逻辑。
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, "/opt/personal-agent")

ENV_PATH = "/etc/personal-agent/env"
JOBS_DIR = "/var/lib/personal-agent/jobs"


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print("用法: pa-run <任务名>   （读 jobs/<任务名>.txt 作为提示词）")
        return 2
    name = argv[0].strip()
    job_file = os.path.join(JOBS_DIR, f"{name}.txt")
    try:
        with open(job_file, encoding="utf-8") as fh:
            prompt = fh.read().strip()
    except OSError as exc:
        print(f"读不到任务文件 {job_file}：{exc}")
        return 2
    if not prompt:
        print(f"任务文件为空：{job_file}")
        return 2

    from dotenv import load_dotenv
    load_dotenv(ENV_PATH)
    from config import load_config
    from deliver import deliver
    from personal_agent import _load_home, build_system_prompt, chat

    cfg = load_config()
    agent_name = os.getenv("AI_NAME", "").strip()
    history = [
        {
            "role": "system",
            "content": build_system_prompt(agent_name=agent_name, channel="定时任务"),
        },
        {"role": "user", "content": prompt},
    ]
    out = chat(history, cfg, False)

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    home = _load_home() or {}
    channel = home.get("channel") or ""
    chat_id = home.get("chat_id") or ""
    if not (channel and chat_id):
        print(f"[{stamp}] {name}: 未设置主渠道（发 /sethome），结果仅落日志\n{out}")
        return 1

    ok, detail = deliver(channel, chat_id, out)
    if ok:
        print(f"[{stamp}] {name}: 已推送{home.get('name') or channel}")
        return 0
    print(f"[{stamp}] {name}: 推送{home.get('name') or channel}失败：{detail}\n{out}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
