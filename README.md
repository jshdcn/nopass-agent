# nopass-agent

私人驻机助理本体。仓库名、产品名、deb 包名与部署路径统一为 `nopass-agent`。

Ubuntu 驻机管家。目标是服务好一台固定的 Ubuntu 服务器（EC2 t4g.small / ARM64），
**不做可移植应用**——因此不需要自带运行时，一切依赖走 apt/snap。

## 设计原则

1. **自有代码是核心资产**：稳定的自有代码打成 deb 长线维护（版本化、可升级可回滚），
   apt/snap 是公共设施层。
2. **模型只通过原生 Function calling 触发执行**：`probe` 在账号权限与网络权限两层硬隔离下观测服务器，
   `propose` 渲染确认卡片由人审批；人发 IM 的 `/sys` 等带外命令在入口处硬编码匹配。
   聊天通道本身不直接执行，模型也不输出斜杠命令文本。
3. **传输方式由运维显式声明**：飞书 `/lark`、钉钉 `/dingtalk`、企微 `/wecom` 三条回调统一经主体
   `receive` 入口收口（默认监听
   `127.0.0.1:9000`，`NOPASS_RECEIVE_HOST` / `NOPASS_RECEIVE_PORT`），按渠道 MODE 分流：
   声明 `webhook` 时由 `receive` 进程内直接调用该渠道的验签模块并派发事件，连接器不常驻、不占本机端口；
   声明 `ws` / `stream` / `both` 才启动连接器进程，`both` 时 `receive` 把请求转发到连接器本机端口。
   代码不内置默认模式：连接器未声明对应的 `*_MODE` 时拒绝启动，`receive` 也不注册该路径（返回 404），
   避免静默替运维选一种传输方式。
   微信服务号固定走 `/wechat`（安全模式验签 + 加解密），秒回 `success`，回复走客服消息接口；
   飞书设 `FEISHU_MODE=webhook` 走 `/lark` + `X-Lark-Signature`/Encrypt Key，设 `ws` 走长连接；
   钉钉设 `DINGTALK_MODE=webhook` 走 `/dingtalk` 验签，设 `stream` 走长连接；
   企微设 `WECOM_MODE=webhook` 走 `/wecom` 验签解密与 `response_url` 回复，设 `ws` 走长连接；
   任一渠道设成 `both` 可两端同时启动。
4. **调度用系统 cron**（`/etc/cron.d/` + `CRON_TZ=Asia/Shanghai`），不自造调度器。

## 包结构

| deb | 内容 |
|---|---|
| `python3-nopass-agent` | 主体：chat 核心、原生 Function calling（`probe` / `propose`）、`/sys` 命令、定时任务执行器 `nopass-run`、统一 HTTP 入站 `receive`、各渠道共用的报文去重 `dedup` |
| `python3-nopass-agent-connector-wecom` | 企微 AIBot 长连接 / HTTP 回调双模式 adapter + systemd unit |
| `python3-nopass-agent-connector-dingtalk` | 钉钉 Stream / HTTP 回调双模式 adapter + systemd unit |
| `python3-nopass-agent-connector-feishu` | 飞书 WebSocket / Webhook 双模式 adapter + systemd unit |
| `python3-nopass-agent-connector-wechat-service` | 微信服务号回调 adapter（`/wechat`）+ systemd unit |

连接器精确依赖主体版本。依赖的第三方 SDK（dingtalk-stream、lark-oapi、wecom-aibot 等）
同样以 deb 装进 `/usr/lib/python3/dist-packages`，全部由 dpkg 管理，无 venv、无 pip。

## 系统布局

```
/opt/nopass-agent/            代码（root 所有，来自 deb）
/etc/nopass-agent/env         配置与凭据（root:<服务账号> 640，不进 deb）
/var/lib/nopass-agent/        状态：jobs/（任务提示词）、cron.log、maintenance.log
/opt/nopass-agent/plugins/    系统级插件目录（管理员或插件 deb 安装，启动时自动加载）
/var/lib/nopass-agent/plugins/ 插件数据目录（${PLUGIN_DATA}）
/etc/cron.d/nopass-agent-*    定时任务调度（一行一个任务）
/usr/lib/systemd/system/        接收入口与连接器 unit（来自 deb）
/usr/local/sbin/agent-maintenance   整机维护脚本（snap/apt/journald/日志轮转）
```

## Agent Plugins 1.1 支持范围

插件按 Agent Plugins 1.1 固定布局发现：`plugin.json`、`skills/`、`mcp.json`、`hooks.json`。

当前已接入：

- Skills：按 Agent Skills 规范读取`SKILL.md`、frontmatter、`scripts/`、`references/`、`assets/`，
  生成技能索引并通过`use_skill`工具按需加载；激活时返回`Skill directory`绝对路径与
  `<skill_resources>`相对清单，模型据此拼出脚本绝对路径交给`probe`执行。
- MCP Server：按MCP 2026-07-28客户端规范连接`stdio`、`streamable-http`与兼容的`sse`，
  只注册MCP tools为动态工具；启动前解析插件内`./command`、`cwd`及
  `${PLUGIN_ROOT}`/`${PLUGIN_DATA}`，省略`cwd`时默认插件根目录。
- 运行态：插件工具与技能按profile的`AGENT_PLUGINS`过滤；单个插件、技能、MCP服务或
  工具故障只跳过该项，不影响其它组件；`/status`显示加载状态与问题计数。
- 打包：系统级插件打成独立deb放`/opt/nopass-agent/plugins/<name>/`，管理员可选安装，
  也可由`/update`只升级本机已安装的插件。

当前未接入：

- Hooks：只解析和校验`hooks.json`，不执行其中handler；`SessionStart`、`UserPromptSubmit`、
  `PreToolUse`、`PostToolUse`、`Stop`事件尚未对插件开放。
- MCP resources/prompts：只接入MCP tools，不接入resources与prompts。

因此本版本支持“Agent Skills+MCP Server”类插件，不宣称完整实现Agent Plugins 1.1；
Hooks排在后续版本。

## 多 profile（弱隔离）

一个进程内按 `(bot_id, uid)` 分流到虚拟 profile，不新建 OS 用户；所有 profile 共用
服务身份执行，隔离靠配置表而不是系统权限。

- `/etc/nopass-agent/profiles.map`：每行 `channel bot_id uid profile`，`#` 注释。
  `channel` 取 `feishu` / `dingtalk` / `wecom` / `wechat-service`（也认 飞书 / 钉钉 / 企业微信 / 微信服务号 / wechat）；
  `bot_id` 是渠道凭据：飞书 `FEISHU_APP_ID`、钉钉 `DINGTALK_CLIENT_ID`、企微 `WECHAT_BOT_ID`、
  微信服务号 `WECHAT_SERVICE_APP_ID`；
  `uid` 是渠道用户标识：飞书 `open_id`、企微 `userid`、微信服务号 `openid`；
  钉钉 `senderStaffId` 只在企业内唯一，写成 `<senderCorpId>:<senderStaffId>`（不用加密的 `sender_id` 兜底）。
- `/etc/nopass-agent/env`：全局共享配置，放渠道凭据、监听/进程配置、超时/重试等非敏感项；
  所有 profile 默认继承，profile 需要时可以覆盖。
- `/etc/nopass-agent/profiles/<profile>.env`：该 profile 自己的 ENV，同 `KEY=VALUE`。
  **私有配置不从全局继承**：模型配置（`AI_BASE_URL`、`AI_MODEL`、`AI_FALLBACKS`）、
  API key（`AI_API_KEY` 及 `AI_FALLBACKS` 内各条的 `api_key`）、`AGENT_TOOLS`、
  `AGENT_PLUGINS`、`AGENT_ALLOW_SHELL` 都只读当前 profile 的 env；没配就是空/默认值，
  不会用到 `hand` 的模型或额度。
- 备选模型链用 `AI_FALLBACKS` 单行 JSON 数组配置，每项 `{"base_url","model","api_key"}`，
  按顺序在主模型失败后尝试；当前只读前 2 个备选（连同主模型共 3 个候选）。
  `base_url` 省略则继承主模型，跨供应商必须显式写 `api_key`，否则该条跳过。
- `AGENT_TOOLS` 按 profile 配置模型 Function calling 工具列表（逗号或空格分隔，如
  `probe,propose` 或对外渠道的 `use_skill,memory`），默认空=不开放工具；与
  `AGENT_ALLOW_SHELL` 解耦：`probe` 是否可用只看 `AGENT_TOOLS`，`AGENT_ALLOW_SHELL=true`
  只管 `/sys` 等命令通道（默认关闭）。
- **长期记忆（`memory` 工具）**：按 profile 隔离存入 `/var/lib/nopass-agent/memory.db`
  （`NOPASS_MEMORY_DB` 可覆盖，权限 600）。不做自由文本 facts，只用三张结构化表，
  表名与字段沿用 risk-agent-extension：`customer_businesses`（业务级）、`business_steps`
  （步骤级，`carrier` 1信息流/2资金流/3服务流/4物流）、`step_risks`（风险级，
  `risk_scheme` 1直接攻击/2劫持/3伪造），隔离列从 `openid` 换成 `profile`。
  模型通过 `memory` 工具的 `get/save/delete/clear` 读写三表，`step/risk` 传了就整组替换；
  用户直接说「清除记忆」不进模型，按当前 profile 清空三表。**自动创建的 profile 默认启用**
  （创建时自动往 `AGENT_TOOLS` 里补 `memory`，模板不用写）；管理员手工创建的 profile
  由管理员决定，默认不启用，需要时在 profile 的 `AGENT_TOOLS` 里显式写 `memory`。
- `AGENT_PLUGINS` 按 profile 控制插件可见性（逗号或空格分隔，如
  `anti-cheating-assistant`），默认空=不启用任何插件；写 `*` 表示全部已安装插件。
  配置后只注入列表内插件的技能索引和MCP工具，`use_skill` 也不能激活未启用插件的技能。
- 系统提示词分段自动生成：基础人设为通用聊天助手；只有配置了 `AGENT_TOOLS` 或启用了
  插件工具才追加工具说明，只有 `AGENT_ALLOW_SHELL=true` 才追加 `/sys` 通道说明，
  没有对应权限就不出现。
- 映射命中的消息才进 profile：会话历史/未送达/待确认按 profile 分键。未映射或拿不到
  用户身份的平台测试/探活流量不进任何 profile，由 adapter 按渠道协议直接确认或忽略。
- **自动建 profile（仅微信服务号）**：全局 env 里设 `PROFILE_AUTO_CREATE=wechat-service` 后，
  陌生用户关注（`subscribe`）或发第一条消息时，adapter 把 `PROFILE_TEMPLATE_PATH`
  （默认 `/etc/nopass-agent/profile.template.env`）复制为
  `/etc/nopass-agent/profiles/auto-<哈希>.env` 并追加一行映射；profile 名取
  `sha256(channel/bot_id/uid)` 前 16 位，不落原始 openid 到文件名。所有用户（含管理员）
  同一套模板、同一套能力，不因身份给特殊权限。模板缺失或为空时不创建、不写映射。
  自动创建的 profile 强制 `AGENT_ALLOW_SHELL=false`（模板写了 true 也覆盖），服务号
  adapter 也固定 `allow_shell=False`：整个服务号渠道不发 `/sys`、`/sethome`、`/update`、
  `/status`（手工映射到既有 profile 同样不开）；`AGENT_TOOLS` 保留模板原有非 shell
  工具（如 `use_skill`，不放 probe/propose）并默认追加 `memory`。
- **取关即删**：收到 `unsubscribe` 后异步删除该用户的映射行与自动创建的 profile 文件，
  并清掉该会话的会话历史、待确认命令，以及自动创建 profile 的长期记忆三表数据
  （手工映射到既有 profile 的用户只删映射与会话历史，不删共用 profile 文件和记忆）。
  微信要求 5 秒内响应，adapter 先回 `success` 再清理。
- **统一 HTTP 入站**：`nopass-agent-receive.service` 监听 `NOPASS_RECEIVE_HOST`:`NOPASS_RECEIVE_PORT`
  （默认 `127.0.0.1:9000`），`/health` 探活，默认把 `/lark`、`/dingtalk`、`/wecom`、`/wechat`
  分别转给对应连接器的本机内部端口；连接器未安装或未开启回调模式时该路径返回 404。
  nginx 只需把这四条路径反代到 `127.0.0.1:9000`。`CONNECTOR_ROUTES` 可覆盖路由表。
- **飞书双模式**：全局 env 里 `FEISHU_MODE` 必填，取 `webhook`（HTTP 回调）/ `ws`（长连接）/
  `both`（同时启动）；未设置或取值无法识别时连接器拒绝启动，`receive` 不注册 `/lark`。
  `webhook` 模式使用 `/lark` 路径，配置 `/etc/nopass-agent/env` 的
  `FEISHU_ENCRYPT_KEY`（必需，用于 `X-Lark-Signature` 验签与密文解密）和
  `FEISHU_VERIFICATION_TOKEN`（可选），内部监听 `FEISHU_WEBHOOK_HOST`（默认 `127.0.0.1`）:
  `FEISHU_WEBHOOK_PORT`（默认 `9001`），由统一 `receive` 转发；消息、引用与确认
  卡片复用与长连接相同的处理逻辑。
- **钉钉双模式**：`DINGTALK_MODE` 必填，取 `webhook`（HTTP 回调）/ `stream`（长连接）/ `both`；
  未设置或取值无法识别时连接器拒绝启动，`receive` 不注册 `/dingtalk`。
  `webhook` 模式走 `/dingtalk`，用 `DINGTALK_SIGN_SECRET`（未配置时退回
  `DINGTALK_CLIENT_SECRET`）按钉钉官方 `HMAC-SHA256(timestamp + "\n" + appSecret)` 验签；
  内部监听 `DINGTALK_WEBHOOK_HOST`:`DINGTALK_WEBHOOK_PORT`（默认 `127.0.0.1:9003`）。
  HTTP 回复与进度走现有 `deliver` 单聊接口。
- **企微双模式**：`WECOM_MODE` 必填，取 `webhook`（HTTP 回调）/ `ws`（长连接）/ `both`；
  未设置或取值无法识别时连接器拒绝启动，`receive` 不注册 `/wecom`。
  `webhook` 模式走 `/wecom`，配置实例级 `WECOM_BOT_TOKEN` 与 `WECOM_BOT_ENCODING_AES_KEY`
  验签解密，内部监听 `WECOM_WEBHOOK_HOST`:`WECOM_WEBHOOK_PORT`（默认 `127.0.0.1:9004`）。
  每条 HTTP 回调的 `response_url` 只用于本条消息的回复，不按会话缓存、不跨消息复用，
  发送失败只记录，不回退长连接。长连接与 HTTP 回调均支持确认卡片（`button_interaction`），
  点击事件按 `template_card_event` 解析后交给编排层 `on_choice` 执行并回显结果。
- **端点域与机器人域分开**：平台应用凭据在
  `/etc/nopass-agent/endpoints/<channel>/apps/*.env`（没有该目录时退回 `/etc/nopass-agent/env`）；
  端点 MODE、监听地址、验签/解密密钥仍按原方式读 `/etc/nopass-agent/env`。机器人域不保存
  平台密钥，`bot_id` 只从入站报文取（飞书 `header.app_id`、钉钉 `robotCode`、企微 `aibotid`、
  服务号 `receive_id`），本地不维护 bot 与传输方式的绑定表；跨企业多租户按独立实例部署。
  分层说明见 `docs/field-domains.md`。
- 自动建/删会写 `/etc/nopass-agent/profiles/` 与 `profiles.map`，服务账号需对二者有写权限：
  `chown root:<服务账号>` 后 `profiles/` 770、`profiles.map` 660（`/etc/nopass-agent` 本身保持
  755 即可，删映射时若原子替换失败会退回就地重写）。权限不够时只记日志、不抛异常，消息照常回复。
  自检：`sudo -u <服务账号> sh -c 'test -w /etc/nopass-agent/profiles && test -w /etc/nopass-agent/profiles.map && echo writable || echo NOT-writable'`。
- 本机 REPL 和定时任务没有 IM 身份，必须显式指定 profile，不再默认任何 profile：
  本机 REPL 用 `--profile <名>` 或 `NOPASS_PROFILE`；`--mock` 只把聊天改为本地回声，
  不跳过 profile 和权限，`/sys` 仍只看该 profile 的 `AGENT_ALLOW_SHELL`；
  `/usr/bin/nopass-run <任务名>` 通过 `NOPASS_PROFILE=<名>` 指定。

## 插件deb安装与升级

系统级插件由管理员以独立deb可选安装，核心包不绑定任何具体插件：

```bash
python3 packaging/build_plugin_deb.py <插件目录> --out dist
sudo apt-get install -y ./dist/nopass-agent-plugin-<插件名>_<版本>_all.deb
```

- 包文件落到 `/opt/nopass-agent/plugins/<plugin.json里的name>/`，归属root、服务账号只读；
  插件运行数据在 `/var/lib/nopass-agent/plugins/<name>/`，升级或卸载代码包时保留。
- 卸载用 `apt-get remove`/`dpkg -r`；装完或卸完重启 receive 与连接器服务后生效，不在deb脚本里
  自动重启全部服务。
- 打哪些插件、打哪个版本，**不在本仓库写死**：`packaging/plugins-source.json`只记插件仓库
  `repo`与Release `release`（默认`jshdcn/nopass-agent-plugins`的`plugins-latest`）。
  插件仓库`build-plugins`任务每轮构建全部插件，产出自己的插件清单
  `.nopass-plugin/marketplace.json`（与`.claude-plugin`那份同构，但条目指向 Agent Plugins 包：
  `name`、`version`、`asset`、`bytes`、`sha256`），随zip一起发布；Claude 那份清单保持原样，
  两份各管一边。本仓库打包时取这份`.nopass-plugin`清单，逐项下载zip、校验sha256、再校验zip里
  `plugin.json`的name/version与清单一致，打成`nopass-agent-plugin-<插件名>_<主包版本>_all.deb`
  （deb版本跟主包对齐，`plugin.json`的上游版本原样保留）。新增插件只要在插件仓库加目录、
  打tag，本仓库不动。
- 构建顺序固定为**先插件、后主体**：`packaging/build_debs.py` 先按清单把全部插件包打完，
  再打主体和四个连接器包。清单取不到、或任一插件下载、摘要校验、版本比对、打包
  失败即整轮中止、非零退出，主体与连接器包一个都不产出——人工打包时先把插件问题处理掉再
  重跑，不存在“主体发出、插件缺席”的产物。
- 每轮打包会写出`dist/plugins.manifest.json`，记录本次**实际打进包里的**插件名与上游版本、
  市场清单名与Release、deb文件名与两个sha256，并原样内嵌进主体包的
  `/opt/nopass-agent/plugins.manifest.json`；该文件同时作为Release资产上传，便于核对某个
  版本到底带了哪些插件、什么版本。
- `/update` 只升级本机**已经安装**的连接器和 `nopass-agent-plugin-*`：release 通道从同一份
  Release 资产里按包名挑选对应插件 deb 并校验 `SHA256SUMS`，develop 通道会按仓库里的
  插件打包清单构建；未安装的插件不会因此被安装，插件版本与主程序版本各自独立，同版本跳过。
- `/status` 会列出已加载插件版本、技能/MCP/工具数量、当前profile是否启用及加载失败项；
  单个插件或组件损坏只跳过该项，不影响其它插件。
- MCP子进程只继承清理后的基础环境（PATH/语言/时区），不继承服务进程的API key等凭据；
  显式配置的headers和env里不要放密钥，管理员安装的插件代码按可信处理。

## 安装后配置

deb 只铺代码、上游 SDK 和 unit，不含凭据与映射表。装完从样例落地四份配置，样例在
`/usr/share/doc/python3-nopass-agent/examples/`。

| 样例 | 目标位置 | 内容 |
|---|---|---|
| `env.example` | `/etc/nopass-agent/env` | 全局渠道凭据与共享运行项（含 `PROFILE_AUTO_CREATE`） |
| `profiles.map.example` | `/etc/nopass-agent/profiles.map` | `channel bot_id uid profile` 映射 |
| `profile.env.example` | `/etc/nopass-agent/profiles/<profile>.env` | 单 profile 模型链、备选与执行开关 |
| `profile.template.env.example` | `/etc/nopass-agent/profile.template.env` | 自动创建 profile 时复制的模板 |

落地步骤：

```bash
sudo mkdir -p /etc/nopass-agent/profiles /var/lib/nopass-agent
sudo cp /usr/share/doc/python3-nopass-agent/examples/env.example /etc/nopass-agent/env
sudo cp /usr/share/doc/python3-nopass-agent/examples/profiles.map.example /etc/nopass-agent/profiles.map
sudo cp /usr/share/doc/python3-nopass-agent/examples/profile.env.example /etc/nopass-agent/profiles/hand.env
sudo cp /usr/share/doc/python3-nopass-agent/examples/profile.template.env.example /etc/nopass-agent/profile.template.env
```

编辑填值（样例占位一律 `CHANGE_ME`）：

- `env`：只填接入渠道的凭据和共享运行项；模型与 API key 不要写这里。
- `profiles.map`：每行一条映射，`bot_id` 填对应渠道凭据，`uid` 填用户标识；钉钉写成 `<corpId>:<staffId>`。
- `profiles/<profile>.env`：主模型、`AI_FALLBACKS` 备选链、`AGENT_TOOLS` 与 `AGENT_ALLOW_SHELL` 只写本文件，不从全局继承；文件名与映射最后一列一致。

权限：配置文件 `root:<服务账号> 640`，`profiles/` 目录 `root:<服务账号> 750`；
状态目录 `/var/lib/nopass-agent/` 属服务账号。服务账号以 unit 的 `User=` 为准。

启动与收尾：

```bash
systemctl daemon-reload
systemctl enable --now nopass-agent nopass-agent-dingtalk nopass-agent-feishu nopass-agent-wechat-service
```

- 主渠道：在 IM 会话里发 `/sethome` 登记当前会话，定时任务推送与运维消息发到这里。
- 定时任务：`/etc/cron.d/nopass-agent-<名>` 一行调度，提示词放 `/var/lib/nopass-agent/jobs/<名>.txt`，执行器 `NOPASS_PROFILE=<名> nopass-run <名>`。

## 构建

在目标服务器上（或在 clone 目录里指定 `NOPASS_SRC`）：

```bash
# 从部署态源码打包
python3 packaging/build_debs.py

# 或从仓库源码打包
NOPASS_SRC=./src python3 packaging/build_debs.py
```

`packaging/plugins-source.json`是插件来源指针，`build_debs.py`据此取插件仓库发布的
`nopass-marketplace.json`，按清单逐项下载、校验sha256与版本，打出
`nopass-agent-plugin-<name>_<version>_all.deb`（版本同本次主包），与五个核心包同目录输出，
供Release一起上传。可用`NOPASS_PLUGIN_MARKETPLACE`直接指定清单（URL或本地文件，离线或复现某次构建时用），
`NOPASS_PLUGIN_CACHE_DIR`指定zip缓存目录（文件名与清单里的`asset`一致时直接使用），
`NOPASS_PLUGINS=0`在明确不需要插件时跳过插件打包。

产物写在 `NOPASS_OUT`（默认 `/tmp`；`/update` 的 Release 下载留档在
`/var/lib/nopass-agent/debs/<tag>/`，develop 编译产物留档在
`/var/lib/nopass-agent/debs/develop-<UTC时间>/`）。
本工具**只打包、不安装**，安装是调用方的事。

## CI 与发布

`build-debs.yml` 跑在 GitHub Actions 托管 runner 上，只用镜像自带的 `python3`、
`apt` 与 `dpkg`，不装 pip、不需要任何密钥。

支持的发行版只有 Ubuntu 26.04，矩阵两格：`ubuntu-26.04`（x64）与 `ubuntu-26.04-arm`
（arm64）。其余发行版与旧版本（Debian、Ubuntu 22.04 / 24.04 等）不在官方验证范围内，
需要的话请自行实装验证。

流程顺序：打包 → apt 装运行时依赖 → `dpkg -i` 实装 → 安装后导入自检（系统 Python
下自有模块从 `/opt/nopass-agent` 加载、三个上游 SDK 与微信加解密模块可导入）→ 跑全部离线回归 →
只读校验上游载荷、飞书 `Crypto -> Cryptodome` 符号链接与五个 systemd unit 是否随包就位
→ 上传 artifact。

- `release-debs.yml` — 只认 `v*` tag 或手动指定一个已存在的 tag：同样的打包步骤，另加
  `SHA256SUMS`，五个核心 deb（以及按插件清单打出的插件 deb）、`plugins.manifest.json`
  与校验文件一起发布到Release资产；同名release已存在时追加覆盖。

发版：

```bash
git tag v0.1.0-2 && git push origin v0.1.0-2
```

版本号规则：

- **正式发布**：`release-debs.yml` 从 tag 剥掉前导 `v` 传入 `NOPASS_VER`（`v0.1.0-2` → `0.1.0-2`），五个包的版本号与连接器 `deps` 互锁都取这个值
- **开发快照包**（CI / 自测）：不传 `NOPASS_VER`，打包器派生 `BASE_VER~dev.UTC时间(YYYYMMDDHHMMSS).短哈希`，如 `0.1.0-2~dev.20261227031500.abc1234`；`~` 让快照按 Debian 规则排在上一个正式版之后、`BASE_VER` 之前，UTC时间串按秒递增保证后打的号更大，短哈希用于回溯提交
- 同一个上游重打（打包修复、上游未变）只增修订号：`0.1.0-1` → `0.1.0-2`；上游有改动再增上游版本
- 快照号严格低于同基线的正式版：例如 `0.1.0-1 < 0.1.0-2~dev.<时间>.<哈希> < 0.1.0-2`。因此每次发完正式版后，要把 main 上的 `BASE_VER` 升到下一个计划发布的版本，否则下一轮 develop 快照会低于已安装的正式版

## 升级 / 回滚

**升级前置检查**：传输方式没有默认值，`FEISHU_MODE`、`DINGTALK_MODE`、`WECOM_MODE`
必须已经显式写在 `/etc/nopass-agent/env` 里（`webhook` / `ws` 或 `stream` / `both`）。
缺值或取值无法识别时，对应连接器拒绝启动，`receive` 也不注册它的回调路径（返回 404）；
unit 是 `Restart=always`，会按 `RestartSec=5` 持续重拉，`journalctl -u <unit>` 里能看到
`*_runtime_invalid` 事件。这属于配置缺失而非升级失败，补齐 env 后重启对应 unit 即可。

**0.3.1 起的行为变化**：声明 `webhook` 的渠道，其连接器 unit 加了
`ExecCondition=/usr/bin/python3 /opt/nopass-agent/connector_gate.py <channel>`，条件不满足时
systemd 直接跳过启动，`systemctl status <unit>` 显示 `condition failed` 且没有进程，这不是故障。
回调由主体 `receive` 进程内验签并派发，四个连接器端口（9001–9004）里，`webhook` 渠道不再监听。
`both` 与 `ws` / `stream` 不受影响。切换成 `ws` / `stream` / `both` 后 `systemctl restart <unit>` 即可恢复常驻。
该条件需要 systemd 243 及以上（Ubuntu 20.04 / Debian 11 起满足）。

`/update` 按公共 env `/etc/nopass-agent/env` 的 `UPDATE_CHANNEL` 选择通道，默认 `release`：

- `UPDATE_CHANNEL=release`：从 GitHub Release 取**已构建好的**包，不在服务器上拉源码、不调用打包器。
  - 读 `releases/latest`（草稿与预发布不算），按 `<包名>_<版本>_all.deb` 从它自报的资产里挑主体 `python3-nopass-agent`、本机已安装的连接器包 + `SHA256SUMS`——不拼文件名，也不要求资产名跨版本固定
  - 未安装的连接器不装，Release 里没有它的资产也不影响；已安装连接器缺资产则中止，避免主体升级后连接器的同版本依赖失配
  - 同时查询本机已安装的 `nopass-agent-plugin-*`，只挑这些已安装包在 Release 里对应架构、且版本不同的插件 deb；未安装插件即使有资产也不动，同版本跳过
  - 每个选中包逐一比对 sha256，摘要缺失或不符就中止，本机不做任何改动
  - 主体、已安装连接器与选中的插件包一起校验通过才安装，然后延迟 5 秒 `daemon-reload` + 重启 receive 与四个连接器
  - 下载留档在 `/var/lib/nopass-agent/debs/<tag>/`，回滚直接拿上一版目录重装
  - 安装带 `--allow-downgrades`，这样从 develop 快照切回当前已发布的旧版 release 时不会被 apt 拒绝（下一次正式版发布后，正式版版本号已高于快照，不再需要降级）
- `UPDATE_CHANNEL=develop`：拉 `main` 分支最新源码编译。
  - 源码检出目录 `/var/lib/nopass-agent/repo`：没有就 `git clone --depth 1 --branch main`，已有就重置 origin 后 `fetch --depth 1 origin main` 并强制切到 `FETCH_HEAD`
  - 调用 `packaging/build_debs.py` 在服务器上打出五个快照版 deb（并按插件索引打出插件deb），留档在 `/var/lib/nopass-agent/debs/develop-<UTC时间>/`
  - 编译成功后安装主体 + 本机已安装连接器 + 本机已安装插件的 deb；未安装连接器和未安装插件都不装；同样延迟 5 秒 `daemon-reload` + 重启 receive 与四个连接器；任一阶段失败即中止，不进入下一步
- `UPDATE_CHANNEL` 其它值直接报错，不访问网络、不改动本机。

公开仓库匿名读即可；机器在共享出口 IP 上时匿名 API 额度（60 次/小时）可能被打满，
此时报 `HTTP 403（API rate limit exceeded）`，配 `GITHUB_TOKEN` 即可提高额度。
资产走 `browser_download_url` 直接下载，不受这个额度限制。

手工装同一批包：

```bash
升级：apt-get install -y --reinstall /var/lib/nopass-agent/debs/<tag或develop-时间>/*.deb
      → systemctl daemon-reload → restart
回滚：apt-get install -y --allow-downgrades --reinstall \
        /var/lib/nopass-agent/debs/<旧tag或develop-时间>/*.deb
```

两个参数各管一件事，不能互相替代：

- `--reinstall`：版本号相同也要重装。不带它 apt 判「已是最新」直接跳过。
- `--allow-downgrades`：装比当前更低的版本。`-y` 下 apt 没有这个参数会直接拒绝（`E: Packages were downgraded and -y was used without --allow-downgrades`），`--reinstall` 管不到降级。

`/update` 始终带 `--reinstall`；`release` 通道另带 `--allow-downgrades` 以支持从 develop 快照切回旧版，
`develop` 通道只向同 `BASE_VER` 下更高的快照版本安装，不带降级参数。

## Agent 参与系统管理

- `/sys <任意 shell 命令>` — shell 通道：接入层剥前缀，以服务账号身份执行
  （sudo 可用），超时 300s/stdin 关闭。支持进度回报的渠道按流式回显：
  输出边产边推，攒够 4096 字符或 2048 字节（先满足者）、满 20 秒、
  命令结束，三者谁先到就推一次；
  单条按 UTF-8 2048 字节再切一刀（钉钉/企微单条上限更小），推送走单独线程串行发送，
  同一会话跨命令也串行，两条长命令重叠时不会并发打渠道、消息不乱序。
  剥掉 ANSI 控制序列，回车刷行只留末段，与终端里看到的可见内容一致
  （仅对 512 字符以内的行成立；超长行会被 `soft_limit` 先切出一段，已推出的
  中间态无法回收。进度条远短于此，日志行基本不含 `\r`）。
  **输出总量不设上限**：服务器产出多少就回显多少。渠道推得慢时由有界队列
  形成背压，命令随之变慢但不会被杀、内容不丢。
  渠道拒收的内容不静默消失：单条先重试一次，仍失败则原文落到
  `/var/lib/nopass-agent/undelivered.jsonl`（0600，可能含命令输出里的凭据）
  作为故障留档，登录服务器可查；`/status` 显示该存档里本会话的条数。
  **adapter 契约**：`notify(text)` 必须返回是否送达——抛异常或返回 `False`
  都算失败。只 print 不返回，编排层就统计不到拒收，等于静默丢失。
  渠道本身故障不做兜底——不探测、不重试补报、不跨渠道改投，
  也不靠坏掉的通道解释自己为什么没送到。
  无输出的长命令仍每 20 秒报一次「仍在执行，已 N 秒」。**仅个人助理渠道开放**
  （wxbot 等对外渠道一律关闭），按当前 profile 的 `AGENT_ALLOW_SHELL` 开关
  实时校验；本机交互模式免校验。设计：命令的作者、审批者、执行者三者同一，
  每个字都是用户自己输入/复制发送的，优于看不到全文的审批流。
  （没有 `notify` 的调用方——脚本或扩展直接调 `respond`——走一次性返回，
  仍截断 4096 字符；那条路径用 `capture_output` 全量入内存，截断是防 OOM
  自保，不是防消息过长。三端 adapter 与本地 REPL 都带 `notify`，都走流式。）
- `probe(command)` — 原生 Function calling 工具：模型提议命令，在独立 systemd 临时单元里执行，
  结果以 `role="tool"` 回写会话历史并再次喂回模型，由模型生成答复吐给 IM。
  **不限制命令本身，不设命令白名单，也不需要人工确认**；IM 侧不设超时，也不把原始输出
  推给聊天用户，因此不进 `undelivered.jsonl`。可读 `/proc` 的进程与内存、挂载与磁盘、
  可读文件内容；无网络、无 systemd 状态、无 journal。
  读端按字节增量读，读满 16KB 即停读并按进程组 + `systemctl kill` 收掉单元，
  再用 4096 字符截断回喂/落 history，不用 `capture_output` 全量入内存。
  能力边界由两层内核级权限兜底：
  - **账号权限**：`DynamicUser=yes`（跑完即销、不留静态账号）、`PrivateTmp=yes`、
    `PrivateIPC=yes`（私有 `/dev/shm`）、`NoNewPrivileges=yes`、`ProtectSystem=strict`
    （根目录整体只读）、`ProtectHome=yes`、`PrivateDevices=yes`；
    `InaccessiblePaths` 封掉 `/etc/nopass-agent`、`/var/lib/nopass-agent` 配置与状态目录，
    `/opt/nopass-agent`（源码与插件）只读可见以便 probe 执行插件/skill 脚本，
    不设任何 `ReadWritePaths` / `StateDirectory`，不在硬盘存留任何内容。
  - **网络权限**：`PrivateNetwork=yes`（独立 netns，只留私有 loopback），不请求自定义
    外部接口，IMDS 与宿主本机服务均不可达；Agent 自身的模型端点与 IM 网关调用在宿主
    进程完成，不受影响。
  - 命令以 `shlex.split` 拆成 argv 直交 `systemd-run --`，不经过 `/bin/sh -c`，
    工作目录为 `/tmp`（`PrivateTmp` 私有 tmpfs）；`--setenv` 只给最小 PATH 与会话上下文，
    AI key 等变量不带进沙箱。`RuntimeMaxSec=60` 是服务端粗拍上限，到点由 systemd 收掉单元；
    外层超时只作 `sudo`/`systemd-run` 异常卡死的兜底。临时单元由本体经免密 sudo 起
    系统级 transient service，启动失败如实返回，不降级成服务身份直跑。
- `propose(command)` — 原生 Function calling 工具：模型提议运维动作，渲染 IM 确认卡片
  （卡片展示与 main 一致的带前缀完整命令，如 `/sys df -h`、`/status`），
  人点接受后走 `match_command` 执行并回显。
  支持一条 shell 命令，或 `/sethome`、`/update`、`/status`（`/update` 耗时较长且会重启
  receive 与四个连接器服务）；不支持确认卡片的渠道不渲染卡片、不附命令注解。
- 工具回环统一由 `_run_tool_loop` 驱动，`respond` 与 `push` 共用：最多 6 轮（前 5 轮
  允许工具、最后 1 轮关闭 `tools` 保证产摘要）；请求体带 `parallel_tool_calls:false`，本地仍只执行首个 call、其余补
  `role="tool"` 回执；回灌前全局清理悬空 `tool_calls` 与孤儿 `tool`，只保留标准字段。
- 定时任务交给系统 cron，不自造调度器。一个任务 = 两个文件：
  `/etc/cron.d/nopass-agent-<名>`（一行调度，比用户 crontab 多一个 user 字段）
  和 `/var/lib/nopass-agent/jobs/<名>.txt`（提示词）。执行器
  `NOPASS_PROFILE=<名> /usr/bin/nopass-run <名>` 只做「读提示词 → 问 LLM → 推主渠道」，
  不存任务、不解析 cron 表达式；未指定 `NOPASS_PROFILE` 直接报错退出。
  任务名只能用小写字母、数字、连字符——cron.d 会忽略含点号的文件名。
- `/sys help` / `/sys status` — 带外命令通道自描述。

## 扩展与可选后端

本体不含业务编排与持久化，两者都由外部模块挂进来；不挂时功能完整，照常独立运行。

| 环境变量 | 模块需提供 | 不配时的行为 |
|---|---|---|
| `NOPASS_EXTENSION` | `handle(content, ctx)` 返回动作列表或 `None`；可选 `context(key, ctx)` 返回追加进 system prompt 的文本 | 没有扩展钩子，只有命令与聊天 |
| `NOPASS_STORE` | `open_store()`，返回对象需有 `append` / `history` | 进程内存，重启即清 |

出口由模型的原生 Function calling 决定：`probe` 在隔离单元执行并回喂模型，`propose` 渲染确认卡片（仅实现了卡片渲染的渠道发出），`memory` 读写当前 profile 的三张长期记忆表，其余 → 普通文本。不支持确认卡片的渠道不发确认件，也不附命令注解。

确认接受后：命令记为 `user`（带【已执行命令】前缀）、结果记为 `assistant` 旁白（带【命令执行结果】前缀）回写会话历史，当条只回显结果，当下不再额外调模型；下一条消息进来时模型读历史即可看到上一步结果。拒绝不留痕、不调模型。

引用回复：被引用消息的原文由接入层归一化成 `reply_text` 上交往编排层；编排层只把这段文本作为【引用消息】旁白拼进本轮用户消息，不感知任何消息 ID，也不做远端兜底。接入层取不到原文时不猜内容。各渠道现状：企微报文内嵌 quote 正文，直接取；飞书在接入层按父消息 ID 拉取正文；**钉钉本期不支持引用原文**——真机报文只带被引用消息的 `originalMsgId`、不带正文，机器人开放平台无按消息 ID 拉正文的接口，本地消息 ID 索引未实现，被引用内容不会进入本轮上下文。报文去重同样在接入层完成，用各渠道自己的报文标识判重，不上交编排层。

挂载失败一律回退并打日志，`/status` 会显示当前存储后端、扩展名与待确认条数。
依赖方向是单向的：扩展依赖本体，本体不认识扩展。

## 日志与 trace_id

业务日志由 `src/logx.py` 接管，统一使用 `logx.log_event(event, **fields)`；交互式 REPL
的终端提示与回复仍直接写 stdout。

事件命名只有一套规则：**事件名只表示阶段、动作或语义类型**，不带渠道名、结果或具体错误类型；
渠道、组件、传输方式、结果、原因、错误类型、耗时和指纹全部放字段。例如发送失败写
`outbound_result(channel="feishu", ok=False, error_type=...)`，不再写 `feishu_send_failed`。
同一失败已有通用事件覆盖时不再重复打一条旧语义日志。

当前共 27 个事件：`inbound_received`、`inbound_normalized`、`inbound_verify`、`inbound_enrich`、
`inbound_event`、`dispatch_result`、`turn_start`、`turn_end`、`tool_call`、`llm_http`、`llm_config`、
`outbound_result`、`outbound_action`、`cli_deliver`、`service_lifecycle`、`service_config`、
`channel_auth`、`config_profile_auto_create`、`config_profile_delete`、`orchestrator_component`、
`orchestrator_choice`、`orchestrator_result`、`plugin_lifecycle`、`mcp_transport`、`mcp_tool_registry`、
`job_run`、`error`。常用字段：`channel`、`component`、`transport`、`stage`、`operation`、`result`、
`reason`、`error_type`、`error`、`elapsed_ms`，以及 `chat_id_fp`/`bot_id_fp` 等指纹；
事件清单与静态约束由 `tests/test_event_naming.py` 校验。

- `log_event` 与标准 `logging` 输出统一为单行 JSON，自动带 `trace_id`。
- HTTP 入站/出站使用 `X-Trace-Id`，跨线程用 `logx.spawn()`，微信服务号队列用
  `logx.enqueue()`，`systemd-run` 子进程用 `NOPASS_TRACE_ID` 环境变量透传。
- 各服务入口调用 `logx.setup()`；每轮请求/消息生成 12 位十六进制随机 `trace_id`，
  `logx.bind_headers()` 大小写不敏感地承接上游 `X-Trace-Id` 并返回可用于恢复上下文的 token。
- 凭据类字段名和 URL 自动转成 `<key>_fp` 指纹；业务标识字段由调用方自行用 `logx.fp()`；
  URL、query、token 与 Authorization 在日志文本中清洗；单字段 256 字、单行 4096 字，
  普通日志 300 条/分钟，ERROR 不限流。

## 测试

```bash
python3 tests/test_logx.py             # 23 项，trace_id 透传、旧日志接管、脱敏与限流
python3 tests/test_observability.py    # 9 项，业务观测事件纯 JSON 输出与字段脱敏
python3 tests/test_event_naming.py     # 4 项，事件名统一清单与禁止渠道/结果入名
python3 tests/test_orchestrator.py     # 138 项，离线，不碰任何真实渠道
python3 tests/test_adapter_dedup.py   # 14 项，公共去重表 + 三端装配，SDK 打桩离线跑
python3 tests/test_feishu_card.py     # 14 项，飞书确认卡片构造与回传解析
python3 tests/test_wecom_card.py      # 33 项，企微确认卡片构造、回传与双入口分派
python3 tests/test_stream_echo.py     # 45 项，流式回显、背压、不丢内容与未送达留档
python3 tests/test_profile.py         # 58 项，多 profile 映射、配置覆盖、会话与授权隔离
python3 tests/test_agent_plugins.py   # 39 项，Agent Plugins 1.1 manifest、路径安全与组件隔离
python3 tests/test_tool_registry.py    # 19 项，动态工具注册、过滤、冲突隔离与编排调用
python3 tests/test_mcp_client.py       # 29 项，MCP 2026-07-28 stdio/HTTP/SSE与插件注入
python3 tests/test_skills.py           # 36 项，Agent Skills完整frontmatter、资源与索引注入
python3 tests/test_skill_e2e.py        # 9 项，端到端：技能激活返回目录、模型拼脚本路径并真实执行
python3 tests/test_plugin_runtime.py   # 32 项，插件运行态、profile可见性、环境隔离与主流程注入
python3 tests/test_plugin_deb.py       # 20 项，插件deb构建、包元数据与安装路径
```

## 依赖的 apt 包

python3 (>=3.14)、python3-dotenv、python3-requests、python3-aiohttp、
python3-cryptography、python3-websockets、python3-httpx、python3-protobuf、
python3-pycryptodome、python3-requests-toolbelt、python3-attr、python3-yarl、
python3-multidict、python3-charset-normalizer、python3-cffi、python3-pycparser

自打包（PyPI wheel 原样解包、按 sha256 校验）：dingtalk-stream、lark-oapi、wecom-aibot。
pyee 走 apt（`python3-pyee`）。飞书 SDK 硬写 `from Crypto.Cipher import AES`，而 Debian 的
pycryptodome 只提供 `Cryptodome` 命名空间，故在飞书连接器 deb 里放一条
`dist-packages/Crypto -> Cryptodome` 的符号链接，不另打兼容包。
