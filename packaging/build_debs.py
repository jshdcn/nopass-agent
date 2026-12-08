#!/usr/bin/env python3
"""personal-agent 四包打包器：主体 1 + 连接器 3。

只负责打包，不负责安装——产物交给部署脚本或 `dpkg -i` 手工装。
（CI 里跑这个脚本，因此绝不能依赖 sudo 安装、也不能依赖目标机才有的依赖包。）

布局：
  /opt/personal-agent/            主体与连接器代码（root:root）
  /usr/lib/systemd/system/        连接器的 unit
  /etc/personal-agent/env         配置（不进 deb，部署时迁移）
  /var/lib/personal-agent/        状态库与日志（不进 deb）
"""
import os
import shutil
import subprocess

# 源码目录：部署态默认 /opt/personal-agent；从仓库打包时用环境变量覆盖，如
#   PA_SRC=/path/to/personal-agent/src python3 build_debs.py
SRC = os.environ.get("PA_SRC", "/opt/personal-agent")
OPT = "/opt/personal-agent"
SYS = "/usr/lib/systemd/system"
# 产物目录：默认 /tmp，CI 里可指到 dist/
OUT = os.environ.get("PA_OUT", "/tmp")

UNIT_TEMPLATE = """[Unit]
Description=Personal agent ({desc})
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
WorkingDirectory={opt}
ExecStart=/usr/bin/python3 {script}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

JOBS = [
    {
        "name": "python3-personal-agent",
        "ver": "0.1.0-1",
        "deps": "python3, python3-dotenv, python3-requests",
        "desc": "personal-agent core (chat + /sys commands + cron runner)",
        "files": ["personal_agent.py", "config.py", "cron_store.py", "pa_cron.py"],
        "units": {},
        "bins": {"/usr/bin/pa-cron": (
            "#!/usr/bin/python3\n"
            "import sys\n"
            "sys.path.insert(0, \"/opt/personal-agent\")\n"
            "from pa_cron import main\n"
            "print(main(sys.argv[1:]))\n"
        )},
    },
    {
        "name": "python3-personal-agent-connector-wecom",
        "ver": "0.1.0-1",
        "deps": ("python3-personal-agent (= 0.1.0-1), python3-aiohttp, "
                 "python3-wecom-aibot, python3-cryptography, python3-dotenv"),
        "desc": "WeCom AIBot long-connection adapter",
        "files": ["wecom_aibot_server.py"],
        "units": {"personal-agent.service": UNIT_TEMPLATE.format(
            desc="WeCom aibot long connection", opt=OPT, script="wecom_aibot_server.py")},
    },
    {
        "name": "python3-personal-agent-connector-dingtalk",
        "ver": "0.1.0-1",
        "deps": ("python3-personal-agent (= 0.1.0-1), python3-aiohttp, "
                 "python3-dingtalk-stream, python3-requests, python3-dotenv"),
        "desc": "DingTalk Stream adapter",
        "files": ["dingtalk_stream_server.py"],
        "units": {"personal-agent-dingtalk.service": UNIT_TEMPLATE.format(
            desc="DingTalk Stream bot", opt=OPT, script="dingtalk_stream_server.py")},
    },
    {
        "name": "python3-personal-agent-connector-feishu",
        "ver": "0.1.0-1",
        "deps": "python3-personal-agent (= 0.1.0-1), python3-lark-oapi, python3-dotenv",
        "desc": "Feishu websocket adapter",
        "files": ["feishu_ws_server.py"],
        "units": {"personal-agent-feishu.service": UNIT_TEMPLATE.format(
            desc="Feishu long connection", opt=OPT, script="feishu_ws_server.py")},
    },
]


def build(job):
    root = "/tmp/pkg"
    subprocess.run(["sudo", "rm", "-rf", root], check=True)
    os.makedirs(f"{root}/DEBIAN")
    os.makedirs(f"{root}{OPT}")
    for f in job["files"]:
        shutil.copy2(f"{SRC}/{f}", f"{root}{OPT}/{f}")
    for dest, content in job.get("bins", {}).items():
        full = root + dest
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
        os.chmod(full, 0o755)
    for u_name, u_content in job["units"].items():
        os.makedirs(f"{root}{SYS}", exist_ok=True)
        with open(f"{root}{SYS}/{u_name}", "w") as fh:
            fh.write(u_content)
    for dirpath, dirs, _ in os.walk(root):
        for d in list(dirs):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(dirpath, d))
    ctrl = (
        f"Package: {job['name']}\n"
        f"Version: {job['ver']}\n"
        f"Architecture: all\n"
        f"Maintainer: personal-agent <root@localhost>\n"
        f"Depends: {job['deps']}\n"
        f"Description: {job['desc']}\n"
    )
    with open(f"{root}/DEBIAN/control", "w") as fh:
        fh.write(ctrl)
    subprocess.run(["sudo", "chown", "-R", "root:root", root], check=True)
    deb = os.path.join(OUT, f"{job['name']}_{job['ver']}_all.deb")
    subprocess.run(["sudo", "dpkg-deb", "-b", root, deb], check=True, capture_output=True)
    print(f"built: {deb} ({os.path.getsize(deb)} bytes)")


if __name__ == "__main__":
    build(JOBS[0])
    for job in JOBS[1:]:
        build(job)
    print("四包全部完成")
