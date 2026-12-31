# 字段分层：连接域 / 机器人域 / 编排域

本次只调整代码与配置归属，不修具体故障。

## 1. 连接域（端点、传输、验签解密、平台应用凭据）

代码入口：`src/endpoints.py`。

| 类别 | 字段 | 归属说明 |
|---|---|---|
| 启停与监听 | `FEISHU_MODE`、`DINGTALK_MODE`、`WECOM_MODE`、`*_WEBHOOK_HOST`、`*_WEBHOOK_PORT`、`WECHAT_SERVICE_LISTEN_HOST`、`WECHAT_SERVICE_LISTEN_PORT` | 决定实例起哪条长连接、开哪个 HTTP 回调端口 |
| 端点验签/解密 | `FEISHU_ENCRYPT_KEY`、`FEISHU_VERIFICATION_TOKEN`、`DINGTALK_SIGN_SECRET`、`WECOM_BOT_TOKEN`、`WECOM_BOT_ENCODING_AES_KEY`、`WECHAT_SERVICE_TOKEN`、`WECHAT_SERVICE_ENCODING_AES_KEY` | 属于端点，不属于某个 bot；同一端点共用同一份 |
| 长连接凭据 | `FEISHU_APP_ID`/`FEISHU_APP_SECRET`（飞书 WS）、`DINGTALK_CLIENT_ID`/`DINGTALK_CLIENT_SECRET`（钉钉 Stream）、`WECHAT_BOT_ID`/`WECHAT_BOT_SECRET`（企微 WS） | 建连、换平台 token 用；不写进 bot 文件 |
| 平台应用凭据 | 飞书 `APP_ID`/`APP_SECRET`、钉钉 `CLIENT_ID`/`CLIENT_SECRET`、微信服务号 `APP_ID`/`APP_SECRET` | 主动调用平台 API 时换 token；放在 `endpoints/<channel>/apps/*.env`，不是 bot 身份配置 |
| 单次入站回复句柄 | `response_url`、`session_webhook`、`message_id`、`req_id`、`stream.id` | 随本条报文产生、随本条消息用完即弃；不落盘、不当 bot 配置 |

目录：

- `/etc/nopass-agent/endpoints/<channel>/endpoint.env`：可选，连接域配置；不存在时退回旧的 `/etc/nopass-agent/env`。
- `/etc/nopass-agent/endpoints/<channel>/apps/<name>.env`：可选，多应用时的平台应用凭据；每个文件只允许应用键，写 `MODE`、端口、EncryptKey 会被忽略。

## 2. 机器人域（身份标识与归属）

代码入口：`src/bot_identity.py`、`src/config.py`。

| 字段 | 说明 |
|---|---|
| `bot_id` | 只从平台报文取：飞书 `header.app_id`、钉钉 `robotCode`、企微 `aibotid`、微信服务号 `receive_id`。不查端点配置兜底。 |
| `profiles.map` 的 `channel bot_id uid profile` | 身份到 profile 的授权关系，属于业务编排层。 |
| `home.json` 的 `channel`、`bot_id`、`target_id`、`session_key` | 主动通知的目标归属；不存平台密钥、不存传输方式。 |
| 会话键 `channel:bot_id:corp_id:user_id` | 编排层隔离会话用；`corp_id`、`user_id`、`chat_id` 是报文身份字段，不是连接配置。 |

机器人域不再有配置文件，不存在 `/etc/nopass-agent/bots/<channel>/*.env` 这层凭据文件。

## 3. 编排/运行域（不属于前两域）

- 模型与 profile：`AI_*`、`AGENT_*`、`NOPASS_PROFILE`、`PROFILE_AUTO_CREATE`、`PROFILE_TEMPLATE_PATH`。
- 宿主入口：`NOPASS_RECEIVE_HOST`/`PORT`、`CONNECTOR_ROUTES`、`NOPASS_ENV_PATH`、`NOPASS_ENDPOINTS_DIR`、`NOPASS_MEMORY_DB`、`UPDATE_CHANNEL`、`GITHUB_TOKEN`。
- 会话上下文：`chat_id`、`sender`、`user_id`、`corp_id`、`text`、`reply_text`、`profile`。

## 4. 平台字段同名/同值的例外

- 飞书：`app_id` 同时是平台应用标识、WS 建连标识和报文 `header.app_id` 里的 bot 标识；配置仍归连接域，`bot_id` 只作为报文出来的值进入编排层。
- 企微 WS：`WECHAT_BOT_ID` 同时是长连接认证标识和机器人标识；配置归连接域，运行时的 bot 身份由连接/报文决定。
- 钉钉：`client_id`/`client_secret` 只归连接域；`robotCode` 才是 bot 身份。二者不做本地映射，出站时 `bot_id` 就是 `robotCode`。

## 5. 代码落点

- 删除 `src/bot_credentials.py`（原先把应用凭据和 bot 身份混在一个“bot 配置”里）。
- 新增 `src/endpoints.py`：连接域配置、端点值读取、应用凭据加载/选择。
- 新增 `src/bot_identity.py`：渠道命名、从报文提取 `bot_id`。
- 各连接器只从 `endpoints.py` 取监听、验签/解密、建连凭据；只从报文/事件取 `bot_id`。
- `deliver.py` 只从 `endpoints.py` 取平台应用凭据；钉钉发送的 `robotCode` 直接用调用方传入的 `bot_id`，不再读 `DINGTALK_ROBOT_CODE`。
- 打包清单同步改为 `bot_identity.py`、`endpoints.py`。
