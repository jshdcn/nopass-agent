#!/bin/bash
# 在 Debian 容器内实装 deb 并跑离线回归；由 build-debs.yml 的 debian 任务挂载执行。
# 挂载点：/debs（产物，只读）、/tests（测试，只读）。
set -euo pipefail

apt-get update -qq
apt-get install -y -qq --no-install-recommends python3 \
  python3-dotenv python3-requests python3-aiohttp \
  python3-websockets python3-pyee python3-cryptography python3-certifi \
  python3-httpx python3-requests-toolbelt python3-pycryptodome

dpkg -i /debs/python3-nopass-agent_*.deb
dpkg -i /debs/*connector-*.deb

python3 - <<'PY'
import sys
sys.path.insert(0, "/opt/nopass-agent")
import config, nopass_agent, orchestrator, dedup, deliver, feishu_card
import lark_oapi.ws.client
import dingtalk_stream
import aibot
print("python", sys.version.split()[0])
print("自有模块位置:", nopass_agent.__file__)
assert nopass_agent.__file__.startswith("/opt/nopass-agent/"), "自有模块未从安装布局加载"
print("import 自检通过")
PY

python3 /tests/test_orchestrator.py
python3 /tests/test_stream_echo.py
python3 /tests/test_adapter_dedup.py
python3 /tests/test_feishu_card.py
