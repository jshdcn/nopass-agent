#!/usr/bin/env python3
"""定时任务执行器：读提示词 -> 喂 LLM -> 推送主渠道。

调度完全交给系统 cron，本文件不解析 cron 表达式、不存任务、不做增删改。

  ／etc/cron.d/personal-agent-<名>   一行，即调度定义
  /var/lib/personal-agent/jobs/<名>.txt   即提示词

cron 行示例（注意 cron.d 比用户 crontab 多一个 user 字段）：
  CRON_TZ=Asia/Shanghai
  0 9 * * * ubuntu /usr/bin/pa-run morning >> /var/lib/personal-agent/cron.log 2>&1

任务名只能用小写字母、数字、连字符：cron.d 会忽略含点号的文件名。
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, "/opt/personal-agent")

import requests

ENV_PATH = "/etc/personal-agent/env"
JOBS_DIR = "/var/lib/personal-agent/jobs"
HOME_FILE = "/var/lib/personal-agent/home.json"
FEISHU_BASE = "https://open.feishu.cn/open-apis"


def _load_home():
    try:
        with open(HOME_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


def send_feishu(chat_id, text):
    """用 requests 直调飞书，不依赖 lark_oapi——主包不该反向依赖连接器包。"""
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret and chat_id):
        print("缺少飞书凭据或 chat_id，无法推送")
        return False
    try:
        r = requests.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret}, timeout=15,
        )
        token = (r.json() or {}).get("tenant_access_token", "")
        if not token:
            print(f"取 tenant_access_token 失败：HTTP {r.status_code} {r.text[:200]}")
            return False
        r = requests.post(
            f"{FEISHU_BASE}/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            timeout=15,
        )
        data = r.json() or {}
        if data.get("code") != 0:
            print(f"飞书发送失败：HTTP {r.status_code} {str(data)[:200]}")
            return False
        return True
    except Exception as exc:
        print(f"飞书推送异常：{exc}")
        return False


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
    from personal_agent import build_system_prompt, chat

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
    channel = (home.get("channel") or "").lower()
    chat_id = home.get("chat_id") or ""

    if channel == "feishu" and chat_id:
        ok = send_feishu(chat_id, out)
        print(f"[{stamp}] {name}: 推送主渠道（{'成功' if ok else '失败'}）")
        return 0 if ok else 1
    if not home:
        print(f"[{stamp}] {name}: 未设置主渠道（发 /sethome），结果仅落日志\n{out}")
        return 1
    print(f"[{stamp}] {name}: 渠道「{home.get('name') or channel}」暂不支持主动推送，结果如下\n{out}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
