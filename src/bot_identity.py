"""机器人身份域：只定义渠道命名和从报文取 bot_id 的规则。

这里不保存任何传输方式、端点密钥、监听地址或平台应用凭据。
bot_id 是业务层标识，值域由渠道协议决定：
  feishu          header.app_id
  dingtalk        robotCode
  wecom           aibotid
  wechat-service  receive_id（明文 XML 里的 AppID）
"""
CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}

BOT_ID_SOURCES = {
    "feishu": "header.app_id",
    "dingtalk": "robotCode",
    "wecom": "aibotid",
    "wechat-service": "receive_id",
}


def channel_key(channel):
    raw = str(channel or "").strip()
    return CHANNEL_ALIASES.get(raw.lower(), CHANNEL_ALIASES.get(raw, raw))


def extract_bot_id(channel, payload):
    """从已验签/已解密的报文里取 bot_id；取不到返回空串，不拿配置兜底。"""
    key = channel_key(channel)
    payload = payload if isinstance(payload, dict) else {}
    if key == "feishu":
        header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        return str(header.get("app_id") or payload.get("app_id") or "").strip()
    if key == "dingtalk":
        return str(payload.get("robotCode") or payload.get("robot_code") or "").strip()
    if key == "wecom":
        return str(payload.get("aibotid") or "").strip()
    if key == "wechat-service":
        return str(payload.get("receive_id") or payload.get("app_id") or "").strip()
    return ""
