#!/usr/bin/env python3
"""cron 执行器：由系统 crontab 调起。

用法：python3 cron_run.py <任务名>

职责单一：读任务 -> 喂 LLM -> 推送结果。不做调度（那是 crontab 的事）。
stdout/stderr 由 crontab 行重定向到 data/cron.log。
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv("/etc/personal-agent/env")

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

import cron_store
from config import load_config
from personal_agent import build_system_prompt, chat


def send_feishu(chat_id, text):
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        print("缺少飞书凭据，无法推送")
        return False
    client = lark.Client.builder().app_id(app_id).app_secret(app_secret).build()
    req = (
        CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        .build()
    )
    resp = client.im.v1.message.create(req)
    if not resp.success():
        print(f"飞书发送失败 code={resp.code} msg={resp.msg}")
        return False
    return True


def main():
    if len(sys.argv) < 2:
        print("用法: cron_run.py <任务名>")
        return 1
    name = sys.argv[1]
    job = {j["name"]: j for j in cron_store.list_all()}.get(name)
    if not job:
        print(f"任务不存在: {name}")
        return 1
    if not job["enabled"]:
        print(f"任务已停用，跳过: {name}")
        return 0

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

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    cron_store.mark_run(name, stamp)

    # 主渠道优先接收所有推送（/sethome 登记到 home.json）
    home = None
    try:
        with open("/var/lib/personal-agent/home.json") as fh:
            home = json.load(fh)
    except Exception:
        pass
    if home and home.get("channel") == "feishu" and home.get("chat_id"):
        ok = send_feishu(home["chat_id"], out)
        print(f"[{stamp}] {name}: 已推送主渠道")
        return 0
    channel = (job.get("channel") or "feishu").lower()
    if channel == "feishu":
        ok = send_feishu(job["chat_id"], out)
        print(f"[{stamp}] {name}: 推送{'成功' if ok else '失败'}")
    else:
        print(f"[{stamp}] {name}: 渠道「{channel}」暂不支持主动推送，结果如下\n{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
