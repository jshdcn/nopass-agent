"""机器人身份与出站凭据读取（不是多机器人路由注册表）。

这里只回答「某个 bot_id 发消息用哪份凭据」，不保存任何传输绑定关系：
不看 MODE，不看监听地址/端口，也不根据 bot 清单挑选入站路由。

多机器人目录：/etc/nopass-agent/bots/<channel>/<name>.env，一个文件一个机器人。
没有该目录或目录里没有 .env 时，退回 /etc/nopass-agent/env 的旧单机器人配置。
"""
import glob
import os

BOTS_ROOT = "/etc/nopass-agent/bots"
ENV_PATH = "/etc/nopass-agent/env"

CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}

# bot 文件只允许放身份和凭据；实例级配置、监听端口、MODE、解密密钥都不进来。
_BOT_KEYS = {
    "feishu": {
        "FEISHU_APP_ID", "FEISHU_APP_SECRET",
    },
    "dingtalk": {
        "DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET", "DINGTALK_ROBOT_CODE",
    },
    "wecom": {
        "WECHAT_BOT_ID", "WECHAT_BOT_SECRET", "WECOM_BOT_ID",
    },
    "wechat-service": {
        "WECHAT_SERVICE_APP_ID", "WECHAT_SERVICE_APP_SECRET",
    },
}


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


def channel_key(channel):
    raw = str(channel or "").strip()
    return CHANNEL_ALIASES.get(raw.lower(), CHANNEL_ALIASES.get(raw, raw))


def _base_env(env_path=None):
    """全局 env + 当前进程环境（进程环境优先）。"""
    path = env_path or os.environ.get("NOPASS_ENV_PATH") or ENV_PATH
    data = _read_env_file(path)
    for key, value in os.environ.items():
        data[key] = value
    return data


def credential_bot_id(channel, cfg):
    """从一份机器人凭据配置里取它的 bot_id。"""
    key = channel_key(channel)
    cfg = cfg or {}
    def get(name):
        return str(cfg.get(name) or "").strip()
    if key == "feishu":
        return get("FEISHU_APP_ID")
    if key == "dingtalk":
        return get("DINGTALK_CLIENT_ID")
    if key == "wecom":
        return get("WECHAT_BOT_ID") or get("WECOM_BOT_ID")
    if key == "wechat-service":
        return get("WECHAT_SERVICE_APP_ID")
    return ""


def load_bot_credentials(channel, env_path=None, bots_dir=None):
    """加载某渠道的机器人凭据配置。

    有 /etc/nopass-agent/bots/<channel>/*.env 时每文件一个机器人，只读取该渠道
    允许的身份/凭据键；否则返回单份旧 env 配置（_legacy=True）。
    """
    key = channel_key(channel)
    root = bots_dir or os.environ.get("NOPASS_BOTS_DIR") or BOTS_ROOT
    base = _base_env(env_path)
    files = sorted(glob.glob(os.path.join(root, key, "*.env")))
    if not files:
        cfg = dict(base)
        cfg["_name"] = "default"
        cfg["_legacy"] = True
        return [cfg]

    allowed = _BOT_KEYS.get(key, set())
    bots = []
    for path in files:
        raw = _read_env_file(path)
        cfg = {name: raw[name] for name in allowed if name in raw}
        cfg["_name"] = os.path.splitext(os.path.basename(path))[0]
        cfg["_source"] = path
        cfg["_legacy"] = False
        bots.append(cfg)
    return bots


def find_bot_credentials(channel, wanted_bot_id, env_path=None, bots_dir=None):
    """按 bot_id 找凭据；wanted_bot_id 为空时仅当只有一个 bot 才返回。"""
    key = channel_key(channel)
    bots = load_bot_credentials(key, env_path=env_path, bots_dir=bots_dir)
    wanted = str(wanted_bot_id or "").strip()
    if wanted:
        for cfg in bots:
            if credential_bot_id(key, cfg) == wanted:
                return cfg
        # 实例 env 里的长连接凭据也允许作为该 bot 的出站凭据，不是传输绑定。
        base = _base_env(env_path)
        if credential_bot_id(key, base) == wanted:
            base["_name"] = "env"
            base["_legacy"] = True
            return base
        return None
    if len(bots) == 1:
        return bots[0]
    return None
