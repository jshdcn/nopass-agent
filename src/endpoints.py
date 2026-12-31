"""端点域：只保存平台应用凭据（换 token、调平台 API 用）。

端点/传输配置（MODE、监听地址、验签/解密密钥）仍由实例 env 管理，本模块不碰。
机器人身份不放在这里；bot_id 由各渠道从入站报文提取。

多应用凭据目录：/etc/nopass-agent/endpoints/<channel>/apps/<name>.env
没有该目录时退回 /etc/nopass-agent/env 里的旧单应用凭据。
"""
import glob
import os

ENDPOINTS_ROOT = "/etc/nopass-agent/endpoints"
ENV_PATH = "/etc/nopass-agent/env"

CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}

_APP_KEYS = {
    "feishu": {"FEISHU_APP_ID", "FEISHU_APP_SECRET"},
    "dingtalk": {"DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET"},
    "wecom": set(),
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


def _base_env(env_path=None):
    """全局 env + 当前进程环境（进程环境优先）。"""
    path = env_path or os.environ.get("NOPASS_ENV_PATH") or ENV_PATH
    data = _read_env_file(path)
    for key, value in os.environ.items():
        data[key] = value
    return data


def channel_key(channel):
    raw = str(channel or "").strip()
    return CHANNEL_ALIASES.get(raw.lower(), CHANNEL_ALIASES.get(raw, raw))


def load_app_credentials(channel, env_path=None, endpoints_dir=None):
    """加载端点域中的应用凭据，每份只含该渠道允许的应用键。"""
    key = channel_key(channel)
    allowed = _APP_KEYS.get(key, set())
    if not allowed:
        return []
    root = endpoints_dir or os.environ.get("NOPASS_ENDPOINTS_DIR") or ENDPOINTS_ROOT
    files = sorted(glob.glob(os.path.join(root, key, "apps", "*.env")))
    apps = []
    if files:
        for path in files:
            raw = _read_env_file(path)
            cfg = {name: raw[name] for name in allowed if name in raw}
            cfg["_name"] = os.path.splitext(os.path.basename(path))[0]
            cfg["_source"] = path
            cfg["_legacy"] = False
            apps.append(cfg)
        return apps

    # 旧部署：应用凭据和端点配置都在实例 env 里。
    base = _base_env(env_path)
    cfg = {name: str(base.get(name) or "").strip()
           for name in allowed if str(base.get(name) or "").strip()}
    if len(cfg) == len(allowed):
        cfg["_name"] = "default"
        cfg["_legacy"] = True
        apps.append(cfg)
    return apps


def app_id_of(channel, cfg):
    """应用凭据自己的标识，只在端点域内部用于选择 token 凭据。"""
    key = channel_key(channel)
    cfg = cfg or {}
    if key == "feishu":
        return str(cfg.get("FEISHU_APP_ID") or "").strip()
    if key == "dingtalk":
        return str(cfg.get("DINGTALK_CLIENT_ID") or "").strip()
    if key == "wechat-service":
        return str(cfg.get("WECHAT_SERVICE_APP_ID") or "").strip()
    return ""


def find_app_credentials(channel, wanted_app_id=None, env_path=None,
                         endpoints_dir=None):
    """按平台应用标识取凭据，返回 (cfg, err)。

    feishu / wechat-service 的应用标识是 app_id，和该渠道的 bot_id 同值。
    dingtalk 的 client_id 是应用凭据；bot_id 是 robotCode，不在这里映射。
    wecom 的主动发送走连接器本地端点，不需要应用凭据表。
    """
    key = channel_key(channel)
    apps = load_app_credentials(key, env_path=env_path, endpoints_dir=endpoints_dir)
    wanted = str(wanted_app_id or "").strip()
    if key in ("feishu", "wechat-service"):
        if wanted:
            for cfg in apps:
                if app_id_of(key, cfg) == wanted:
                    return cfg, ""
            return None, f"未找到 {key} 应用凭据：{wanted}"
        if len(apps) == 1:
            return apps[0], ""
        if not apps:
            return None, f"未配置 {key} 应用凭据"
        return None, f"{key} 配置了多份应用凭据，必须指定 bot_id/app_id"
    if key == "dingtalk":
        if len(apps) == 1:
            return apps[0], ""
        if not apps:
            return None, "未配置钉钉应用凭据"
        return None, "钉钉端点配置了多份应用凭据，当前实例无法按 bot_id 区分"
    return {}, ""
