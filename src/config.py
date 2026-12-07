"""配置加载：优先环境变量，其次 .env 文件。"""
import os

DEFAULTS = {
    "WECHAT_APP_ID": "",
    "WECHAT_APP_SECRET": "",
    "WECHAT_TOKEN": "",
    "WECHAT_ENCODING_AES_KEY": "",
    "WECHAT_MODE": "safe",
    "FEISHU_APP_ID": "",
    "FEISHU_APP_SECRET": "",
    "FEISHU_VERIFICATION_TOKEN": "",
    "FEISHU_ENCRYPT_KEY": "",
    "LISTEN_HOST": "127.0.0.1",
    "LISTEN_PORT": "9000",
    "DB_PATH": "/opt/wxbot/data/wxbot.db",
    "AI_PRIMARY_NAME": "primary",
    "AI_BASE_URL": "",
    "AI_API_KEY": "",
    "AI_MODEL": "",
    "AI_TIMEOUT": "25",
    # 429 等限流的短退避秒数
    "AI_RETRY_DELAY": "3",
    "AGENT_ENABLED": "true",
    # anticheat=反作弊模式（默认，不挂 ops 工具）；personal=个人 Agent 模式（挂载自运维工具）
    "AGENT_MODE": "anticheat",
    "AGENT_MAX_ROUNDS": "4",
    "WORKFLOW_ENABLED": "true",
    "RISK_BATCH_WORKERS": "4",
    "LOCAL_RAG_ENABLED": "true",
    "LOCAL_RAG_DB_PATH": "/opt/wxbot/data/local_rag_final.db",
    "LOCAL_RAG_TOP_K": "3",
    "GOOGLE_API_KEY": "",
    "RAG_API_KEY": "",
    "AI_BACKUP_NAME": "backup",
    "AI_BACKUP_BASE_URL": "",
    "AI_BACKUP_API_KEY": "",
    "AI_BACKUP_MODEL": "",
    # 第二备选（兜底）：通常跨供应商
    "AI_BACKUP2_NAME": "backup2",
    "AI_BACKUP2_BASE_URL": "",
    "AI_BACKUP2_API_KEY": "",
    "AI_BACKUP2_MODEL": "",
    "AI_SYSTEM_PROMPT_FILE": "/opt/wxbot/prompt.md",
    "AI_SYSTEM_PROMPT": (
        "你是「不过反作弊」公众号的智能助手，专注反作弊与风控领域的知识问答。"
        "回答简洁、准确、克制，不确定时如实说明，不编造事实。"
    ),
    "WELCOME_TEXT": (
        "你好，我是一名反作弊专家，可以提供反作弊领域的专业建议。"
    ),
    "WORKERS": "4",
    # 进度心跳：长程任务期间立刻回「已收到」、每 20s 一句进度，任务结束即停。
    "HEARTBEAT_ENABLED": "true",
    "HEARTBEAT_INTERVAL": "20",
    "LOG_LEVEL": "INFO",
}


def _load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


def load_config(env_path=None):
    env_path = env_path or "/etc/personal-agent/env"
    if not os.path.exists(env_path):
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    _load_env_file(env_path)
    cfg = dict(DEFAULTS)
    for key in cfg:
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg
