"""配置加载：默认值 < env 文件 < 进程环境；profile 文件覆盖全局配置。"""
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
    "AI_PRIMARY_NAME": "primary",
    "AI_NAME": "",
    "AI_BASE_URL": "",
    "AI_API_KEY": "",
    "AI_MODEL": "",
    "AI_TIMEOUT": "25",
    # 429 等限流的短退避秒数
    "AI_RETRY_DELAY": "3",
    "AGENT_ENABLED": "true",
    # anticheat=反作弊模式（默认，不挂 ops 工具）；personal=个人助理模式（挂载自运维工具）
    "AGENT_MODE": "anticheat",
    # 是否开放 /sys 等执行类命令；按 profile 配置，默认关闭
    "AGENT_ALLOW_SHELL": "false",
    # 该 profile 可用的模型工具列表（逗号/空格分隔，如 probe,propose）；默认空=不开放工具
    "AGENT_TOOLS": "",
    "WORKFLOW_ENABLED": "true",
    "RISK_BATCH_WORKERS": "4",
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

PROFILE_MAP_PATH = "/etc/nopass-agent/profiles.map"
PROFILES_DIR = "/etc/nopass-agent/profiles"

# 这些配置属于 profile 自己，不能从全局 /etc/nopass-agent/env 继承：
# 否则一个没单独配置的 profile 会直接用到管理员 profile 的模型 key/工具开关。
# 全局 env 只保留渠道凭据、监听地址等所有 profile 共用的项。
PROFILE_SCOPED_PREFIXES = ("AI_",)
PROFILE_SCOPED_KEYS = frozenset({
    "AGENT_ALLOW_SHELL",
    "AGENT_TOOLS",
    "AGENT_MODE",
    "AGENT_ENABLED",
    "WORKFLOW_ENABLED",
    "LOCAL_RAG_TOP_K",
    "GOOGLE_API_KEY",
    "RAG_API_KEY",
})


def _is_profile_scoped(key):
    return key.startswith(PROFILE_SCOPED_PREFIXES) or key in PROFILE_SCOPED_KEYS


def _read_env_file(path):
    values = {}
    try:
        fh = open(path, "r", encoding="utf-8")
    except OSError:
        return values
    with fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config(env_path=None):
    """读全局配置：DEFAULTS < env 文件 < 当前进程环境。"""
    env_path = env_path or "/etc/nopass-agent/env"
    if not os.path.exists(env_path):
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    file_values = _read_env_file(env_path)
    cfg = dict(DEFAULTS)
    for key in cfg:
        if key in os.environ:
            cfg[key] = os.environ[key]
        elif key in file_values:
            cfg[key] = file_values[key]
    return cfg


CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom",
}


def _channel_key(name):
    raw = (name or "").strip()
    return CHANNEL_ALIASES.get(raw.lower(), CHANNEL_ALIASES.get(raw, raw))


def resolve_profile(channel, bot_id, uid, map_path=None):
    """(channel, bot_id, uid) -> profile 名；未命中返回空串。

    映射表每行四列：channel bot_id uid profile；# 开头为注释。
    channel 取 feishu / dingtalk / wecom（也认 飞书 / 钉钉 / 企业微信）。
    空 channel / bot_id / uid 直接返回空，平台测试或探活流量不会落到任何 profile。
    """
    channel = _channel_key(channel)
    bot_id = (bot_id or "").strip()
    uid = (uid or "").strip()
    if not (channel and bot_id and uid):
        return ""
    path = map_path or PROFILE_MAP_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) < 4:
                    continue
                if (_channel_key(parts[0]) == channel
                        and parts[1] == bot_id and parts[2] == uid):
                    return parts[3]
    except OSError:
        return ""
    return ""


def load_profile_config(profile, env_path=None, profiles_dir=None):
    """全局共享配置 + 当前 profile 自己的 env 文件。

    模型、工具、人设等 profile 级配置只从 profiles/<名>.env 读取；
    全局 env（或进程环境）里的同名项先重置为默认值，避免跨 profile 泄漏。
    """
    cfg = load_config(env_path)
    for key in list(cfg):
        if _is_profile_scoped(key):
            cfg[key] = DEFAULTS.get(key, "")
    if profile:
        path = os.path.join(profiles_dir or PROFILES_DIR, f"{profile}.env")
        cfg.update(_read_env_file(path))
        cfg["NOPASS_PROFILE"] = profile
    return cfg


def resolve_profile_config(channel, bot_id, uid, map_path=None, env_path=None,
                           profiles_dir=None):
    """一次解析出 (profile, cfg)；未命中返回 ("", {})。"""
    profile = resolve_profile(channel, bot_id, uid, map_path=map_path)
    if not profile:
        return "", {}
    return profile, load_profile_config(
        profile, env_path=env_path, profiles_dir=profiles_dir)


def profile_allows_shell(cfg):
    return str((cfg or {}).get("AGENT_ALLOW_SHELL") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
