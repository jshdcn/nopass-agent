# 分层术语与本次纠正范围

层级从上到下：**端点域 → 机器人域 → 会话域 → 消息域**。

- 一个端点可以承载多个机器人（例如一个 Webhook 地址，或一条长连接）。
- 一个机器人可以对应多个用户/会话。
- 一条会话可以有多条消息。

## 本次只纠正两类错层

### 1. 平台应用凭据放回端点域

之前：`/etc/nopass-agent/bots/<channel>/*.env` 把 `*_APP_SECRET`、`DINGTALK_CLIENT_SECRET`、`WECHAT_BOT_SECRET`、`WECHAT_SERVICE_APP_SECRET` 等平台应用凭据和 bot 身份放在同一个目录，由 `src/bot_credentials.py` 一边当 bot 配置读，一边拿去换 token/发消息。

现在：`src/bot_credentials.py` 和 bot 目录里的凭据配置去掉，端点域新增 `src/endpoints.py`，平台应用凭据改放 `/etc/nopass-agent/endpoints/<channel>/apps/*.env`；没有该目录时退回旧的 `/etc/nopass-agent/env` 单应用配置。`deliver.py`、飞书 client、微信服务号 token 都从端点域取应用凭据。

端点自身的模式、监听地址、验签/解密密钥仍在 `/etc/nopass-agent/env`，这次没有改它们的读取方式。

### 2. 钉钉的 `client_id` 与 `robotCode` 分开

之前：钉钉 Stream 把 `DINGTALK_CLIENT_ID` 当 `bot_id`，拿它查 profile；出站也允许用 `DINGTALK_ROBOT_CODE` 或 `client_id` 兜底。

现在：`client_id/client_secret` 只归端点域，用于建连和换 token；`bot_id` 只从报文里的 `robotCode` 取。钉钉 Stream 的 `BotHandler` 不再接收 `client_id`，从 `callback.data.robotCode` 取 bot 身份；出站直接使用调用方传入的 `bot_id` 作为 `robotCode`。

## 没有动的字段

- 机器人域身份：`profiles.map` 的 `(channel, bot_id, uid) -> profile`、`home.json` 的 `channel/bot_id/target_id/session_key`。
- 会话域：`channel:bot_id:corp_id:user_id` 会话键、`chat_id`、`sender`。
- 消息域：`message_id`、`text`、`reply_text`、`response_url`、`session_webhook`、`req_id` 等单条消息/单次回复句柄。
- 连接器的 MODE、端口、验签/解密密钥读取方式。
- 其他具体故障修复。
