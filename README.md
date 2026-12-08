# personal-agent

Ubuntu 驻机管家。目标是服务好一台固定的 Ubuntu 服务器（EC2 t4g.small / ARM64），
**不做可移植应用**——因此不需要自带运行时，一切依赖走 apt/snap。

## 设计原则

1. **自有代码是核心资产**：稳定的自有代码打成 deb 长线维护（版本化、可升级可回滚），
   apt/snap 是公共设施层。
2. **LLM 零工具、零执行能力**：聊天通道只产文本；一切管理动作走 `/sys` 带外命令，
   在入口处硬编码匹配，模型看不到也调不到。
3. **全部出站长连接**：企微 WS / 钉钉 Stream / 飞书 WebSocket，无公网入口、无回调加解密。
4. **调度用系统 cron**（`/etc/cron.d/` + `CRON_TZ=Asia/Shanghai`），不自造调度器。

## 包结构

| deb | 内容 |
|---|---|
| `python3-personal-agent` | 主体：chat 核心、`/sys` 命令、定时任务执行器 `pa-run` |
| `python3-personal-agent-connector-wecom` | 企微 AIBot 长连接 adapter + systemd unit |
| `python3-personal-agent-connector-dingtalk` | 钉钉 Stream adapter + systemd unit |
| `python3-personal-agent-connector-feishu` | 飞书 WebSocket adapter + systemd unit |

连接器精确依赖主体版本。依赖的第三方 SDK（dingtalk-stream、lark-oapi、wecom-aibot 等）
同样以 deb 装进 `/usr/lib/python3/dist-packages`，全部由 dpkg 管理，无 venv、无 pip。

## 系统布局

```
/opt/personal-agent/            代码（root 所有，来自 deb）
/etc/personal-agent/env         配置与凭据（root:ubuntu 640，不进 deb）
/var/lib/personal-agent/        状态：jobs/（任务提示词）、cron.log、maintenance.log
/etc/cron.d/personal-agent-*    定时任务调度（一行一个任务）
/usr/lib/systemd/system/        连接器 unit（来自 deb）
/usr/local/sbin/agent-maintenance   整机维护脚本（snap/apt/journald/日志轮转）
```

## 构建

在目标服务器上（或在 clone 目录里指定 `PA_SRC`）：

```bash
# 从部署态源码打包
python3 packaging/build_debs.py

# 或从仓库源码打包
PA_SRC=./src python3 packaging/build_debs.py
```

产物写在 `PA_OUT`（默认 `/tmp`；`/update` 用 `/var/lib/personal-agent/debs`）。
本工具**只打包、不安装**，安装是调用方的事。

## 升级 / 回滚

```bash
升级：改代码 → 重新打包 → apt-get install -y --reinstall ./产物/*.deb
      → systemctl daemon-reload → restart
回滚：apt-get install -y --reinstall ./<旧版本 deb>
```

版本号目前写死在打包器里（`0.1.0-1`），所以升级必须带 `--reinstall`，
否则 apt 会判为「已是最新」直接跳过。

## Agent 参与系统管理

- `/sys <任意 shell 命令>` — shell 通道：接入层剥前缀，以 ubuntu 身份执行
  （sudo 可用），超时 60s/输出截断/stdin 关闭。**仅个人助理渠道开放**
  （wxbot 等对外渠道一律关闭），白名单 `AGENT_SYS_ALLOWED_USERS` 按 sender
  实时校验；本机交互模式免名单。设计：命令的作者、审批者、执行者三者同一，
  每个字都是用户自己输入/复制发送的，优于看不到全文的审批流。
- 定时任务交给系统 cron，不自造调度器。一个任务 = 两个文件：
  `/etc/cron.d/personal-agent-<名>`（一行调度，比用户 crontab 多一个 user 字段）
  和 `/var/lib/personal-agent/jobs/<名>.txt`（提示词）。执行器 `/usr/bin/pa-run <名>`
  只做「读提示词 → 问 LLM → 推主渠道」，不存任务、不解析 cron 表达式。
  任务名只能用小写字母、数字、连字符——cron.d 会忽略含点号的文件名。
- `/sys help` / `/sys status` — 带外命令通道自描述。

## 依赖的 apt 包

python3 (>=3.14)、python3-dotenv、python3-requests、python3-aiohttp、
python3-cryptography、python3-websockets、python3-httpx、python3-protobuf、
python3-pycryptodome、python3-requests-toolbelt、python3-attr、python3-yarl、
python3-multidict、python3-charset-normalizer、python3-cffi、python3-pycparser

自打包（PyPI → deb）：dingtalk-stream、lark-oapi、wecom-aibot、pyee、
pycryptodome-crypto-compat（Debian 的 pycryptodome 用 `Cryptodome` 命名空间，
此包提供 `Crypto` 符号链接别名）。
