"""连接域：端点、传输模式、监听地址、验签/解密密钥、平台应用凭据。

本模块只回答“这条连接/这个应用怎么连、怎么验签、用哪份应用凭据换 token”。
它不保存 bot_id，不查 profile，不决定某条消息由谁处理，也不看 home。

目录约定：
  /etc/nopass-agent/endpoints/<channel>/endpoint.env
      可选，端点/传输配置；没有时退回旧的 /etc/nopass-agent/env。
  /etc/nopass-agent/endpoints/<channel>/apps/<name>.env
      可选，一个文件一份平台应用凭据（同一端点下可以为多个 bot 换 token）。
      没有 apps 目录时，把端点 env 里的单套应用凭据当默认应用。

字段归属：
  endpoint.env（连接域）
      *_MODE, *_WEBHOOK_HOST/PORT, *_LISTEN_HOST/PORT,
      FEISHU_ENCRYPT_KEY/VERIFICATION_TOKEN,
      DINGTALK_SIGN_SECRET,
      WECOM_BOT_TOKEN/ENCODING_AES_KEY,
      WECHAT_SERVICE_TOKEN/ENCODING_AES_KEY
  apps/*.env（连接域内的应用凭据，不是 bot 身份文件）
      feishu          FEISHU_APP_ID / FEISHU_APP_SECRET
      dingtalk        DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET
      wechat-service  WECHAT_SERVICE_APP_ID / WECHAT_SERVICE_APP_SECRET
"""
import glob
import os

from bot_identity import channel_key

ENDPOINTS_ROOT = "/etc/nopass-agent/endpoints"
ENV_PATH = "/etc/nopass-agent/env"

_APP_KEYS = {
    "feishu": {"FEISHU_APP_ID", "FEISHU_APP_SECRET"},
    "dingtalk": {"DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET"},
    "wecom": set(),
    "wechat-service": {
        "WECHAT_SERVICE_APP_ID", "WECHAT_SERVICE_APP_SECRET",
    },
}

# 端点/连接域键，仅用于文档化与过滤 endpoint.env。
_TRANSPORT_KEYS = {
    "feishu": {
        "FEISHU_MODE", "FEISHU_WEBHOOK_HOST", "FEISHU_WEBHOOK_PORT",
        "FEISHU_ENCRYPT_KEY", "FEISHU_VERIFICATION_TOKEN",
        "FEISHU_APP_ID", "FEISHU_APP_SECRET",
    },
    "dingtalk": {
        "DINGTALK_MODE", "DINGTALK_WEBHOOK_HOST", "DINGTALK_WEBHOOK_PORT",
        "DINGTALK_SIGN_SECRET", "DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET",
    },
    "wecom": {
        "WECOM_MODE", "WECOM_WEBHOOK_HOST", "WECOM_WEBHOOK_PORT",
        "WECOM_BOT_TOKEN", "WECOM_BOT_ENCODING_AES_KEY",
        "WECHAT_BOT_ID", "WECHAT_BOT_SECRET", "WECOM_BOT_ID",
    },
    "wechat-service": {
        "WECHAT_SERVICE_LISTEN_HOST", "WECHAT_SERVICE_LISTEN_PORT",
        "WECHAT_SERVICE_TOKEN", "WECHAT_SERVICE_ENCODING_AES_KEY",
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


def endpoint_env(channel, env_path=None, endpoints_dir=None):
    """返回连接域配置。

    有 endpoints/<channel>/endpoint.env 时只让其中的端点域键覆盖旧 env；
    没有时完全退回旧 env，保证单 bot 部署兼容。
    """
    key = channel_key(channel)
    data = _base_env(env_path)
    root = endpoints_dir or os.environ.get("NOPASS_ENDPOINTS_DIR") or ENDPOINTS_ROOT
    path = os.path.join(root, key, "endpoint.env")
    override = _read_env_file(path)
    allowed = _TRANSPORT_KEYS.get(key, set())
    if override:
        for name, value in override.items():
            if name in allowed:
                data[name] = value
    return data


def endpoint_value(channel, name, default="", env_path=None, endpoints_dir=None):
    value = str(endpoint_env(channel, env_path=env_path,
                             endpoints_dir=endpoints_dir).get(name) or "").strip()
    return value or default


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
    base = endpoint_env(key, env_path=env_path, endpoints_dir=endpoints_dir)
    cfg = {name: str(base.get(name) or "").strip()
           for name in allowed if str(base.get(name) or "").strip()}
    if len(cfg) == len(allowed):
        cfg["_name"] = "default"
        cfg["_legacy"] = True
        apps.append(cfg)
    return apps


def app_id_of(channel, cfg):
    """应用凭据自己的标识；只在端点域内用来选 token 凭据，不当作 bot_id。"""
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
