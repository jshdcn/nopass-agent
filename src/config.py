"""配置加载：默认值 < env 文件 < 进程环境；profile 文件覆盖全局配置。"""
import os

DEFAULTS = {
    "FEISHU_APP_ID": "",
    "FEISHU_APP_SECRET": "",
    "AI_NAME": "",
    "AI_BASE_URL": "",
    "AI_API_KEY": "",
    "AI_MODEL": "",
    "AI_TIMEOUT": "25",
    # 429 等限流的短退避秒数
    "AI_RETRY_DELAY": "3",
    # 备选模型链：JSON 数组，每项 {"base_url","model","api_key"}，按顺序尝试；当前只读前 2 项
    "AI_FALLBACKS": "",
    # /update 通道：release=GitHub Release 已构建包；develop=main 分支源码编译
    "UPDATE_CHANNEL": "release",
    # 是否开放 /sys 等执行类命令；按 profile 配置，默认关闭
    "AGENT_ALLOW_SHELL": "false",
    # 当前 profile 可用的模型工具列表（逗号/空格分隔）；默认空=不开放
    "AGENT_TOOLS": "",
    # 当前 profile 可见的插件名列表（逗号/空格分隔）；默认空=全部已安装插件
    "AGENT_PLUGINS": "",
}

PROFILE_MAP_PATH = "/etc/nopass-agent/profiles.map"
PROFILES_DIR = "/etc/nopass-agent/profiles"

# 这些配置属于 profile 私有，不从全局 /etc/nopass-agent/env 继承：
# - 模型配置与各类 API key：每个 profile 各配各的；
# - AGENT_TOOLS、AGENT_ALLOW_SHELL：按用户授权项，不能共用全局默认。
# 系统提示词不设配置项，由代码按 profile 的工具/执行权限分段自动生成。
# 其余（渠道凭据、监听/进程配置、超时/重试等非敏感项）可放全局 env 共享，
# profile 需要时仍可在自己的 env 里覆盖。
PROFILE_ONLY_KEYS = frozenset({
    "AI_BASE_URL",
    "AI_MODEL",
    "AI_API_KEY",
    "AI_FALLBACKS",
    "AGENT_ALLOW_SHELL",
    "AGENT_TOOLS",
    "AGENT_PLUGINS",
})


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
    """全局共享配置 + 当前 profile 私有配置。

    全局 env 提供渠道、监听、超时等共享项；模型配置、API key、系统提示词、
    工具列表与命令授权是 profile 私有，先清掉全局/进程环境里的同名项，
    再叠加 profiles/<profile>.env。profile 仍可覆盖全局其它非敏感项。
    """
    cfg = load_config(env_path)
    for key in PROFILE_ONLY_KEYS:
        if key in cfg:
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
