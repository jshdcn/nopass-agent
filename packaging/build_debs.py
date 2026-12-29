#!/usr/bin/env python3
"""nopass-agent 1.0 两层打包器：主体 1 + 连接器插件 4 + 上游插件。

只打包，不安装，全程不调用 pip / apt install：
  - 主体 python3-nopass-agent 只包含宿主代码，依赖 Ubuntu 仓库的 python3-* 包；
  - connectors/ 下每个带 plugin.json 的连接器打成标准插件 deb
    nopass-agent-plugin-<name>_<版本>_all.deb，内含 connector stdio MCP Server；
  - packaging/plugins.json 列出的普通插件由 upstream_plugin.py 打成插件 deb。

环境变量：
  NOPASS_SRC     源码目录，默认 /opt/nopass-agent；从仓库打包时指到 ./src
  NOPASS_OUT     产物目录，默认 /tmp
  NOPASS_VER     显式指定正式版本号（如 1.0.0-1）；缺省走开发快照号
                 BASE_VER~dev.UTC时间(YYYYMMDDHHMMSS).短哈希，低于即将发布的 BASE_VER 且高于
                 上一个正式版，保证后打的快照号更大、可回溯提交
  NOPASS_PLUGIN_LIST 可选插件打包清单，默认 packaging/plugins.json；
                 每项记录插件名、上游Release仓库/tag/资产/sha256，
                 逐项校验摘要并产出 nopass-agent-plugin-*.deb
  NOPASS_PLUGIN_CACHE_DIR 可选上游插件zip缓存目录，存在与asset同名的文件时直接使用
"""
import datetime
import os
import shutil
import subprocess
import sys
import tempfile

# 当前上游基线版本；同一个上游重打（打包修复、上游未变）时只增修订号。
BASE_VER = "1.0.0"


def _git_shortsha():
    """当前提交短哈希；不在 git 检出里时退化为 nogit，打包不能因此崩。"""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, timeout=10, check=True,
        )
        return out.stdout.strip() or "nogit"
    except (OSError, subprocess.SubprocessError):
        return "nogit"


def _snapshot_version():
    """开发快照号：BASE_VER~dev.UTC时间(YYYYMMDDHHMMSS).短哈希。

    Debian 版本排序里 `~` 低于正式版：上一个正式版 < 本轮所有快照 < BASE_VER。
    UTC时间串按秒递增保证后打的快照号更大，短哈希用于回溯提交。
    """
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"{BASE_VER}~dev.{ts}.{_git_shortsha()}"


VERSION = os.environ.get("NOPASS_VER", "").strip() or _snapshot_version()

SRC = os.environ.get("NOPASS_SRC", "/opt/nopass-agent")
OPT = "/opt/nopass-agent"
SYS = "/usr/lib/systemd/system"
OUT = os.environ.get("NOPASS_OUT", "/tmp")
# 配置样例（env / profiles.map / profile.env 模板），随主体包铺到 doc/examples
EXAMPLES = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), os.pardir, "examples"
))
# 工作目录放磁盘（/var/tmp），不放 /tmp：容器/VM 上 /tmp 常是 tmpfs，
# 占用直接吃 RAM，打包解 wheel 约 100M/次，堆满后会触发
# "Disk quota exceeded" 且把内存压到 OOM。NOPASS_WORK_DIR 可覆盖。
WORK = tempfile.mkdtemp(
    prefix="nopass-build-",
    dir=os.environ.get("NOPASS_WORK_DIR") or "/var/tmp",
)

UNIT_TEMPLATE = """[Unit]
Description=nopass-agent ({desc})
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
        "name": "python3-nopass-agent",
        "deps": ("python3, python3-dotenv, python3-requests, "
                 "python3-cryptography"),
        "desc": "nopass-agent host (HTTP receive + orchestration + cron runner)",
        "files": ["nopass_agent.py", "config.py", "nopass_run.py", "deliver.py",
                  "connector_sdk.py", "connector_runtime.py", "receive.py",
                  "im_host.py", "orchestrator.py", "dedup.py",
                  "agent_plugins.py", "tool_registry.py", "mcp_client.py",
                  "agent_skills.py", "plugin_runtime.py", "profile_memory.py"],
        "units": {"nopass-agent.service": UNIT_TEMPLATE.format(
            desc="HTTP receive + orchestration host", opt=OPT,
            script="im_host.py")},
        "examples": True,
        "bins": {"/usr/bin/nopass-run": (
            "#!/usr/bin/python3\n"
            "import sys\n"
            "sys.path.insert(0, \"/opt/nopass-agent\")\n"
            "from nopass_run import main\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )},
    },
]

def build(job):
    job = dict(job)
    job["ver"] = VERSION
    job["deps"] = job["deps"].format(ver=VERSION)
    root = os.path.join(WORK, "pkg-" + job["name"])
    if os.path.isdir(root):
        shutil.rmtree(root)
    os.makedirs(os.path.join(root, "DEBIAN"))

    for f in job["files"]:
        src = os.path.join(SRC, f)
        if not os.path.exists(src):
            raise SystemExit(f"缺少源文件：{src}")
        dst = os.path.join(root + OPT, f)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)

    for dest, content in job.get("bins", {}).items():
        full = root + dest
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
        os.chmod(full, 0o755)

    for u_name, u_content in job.get("units", {}).items():
        os.makedirs(root + SYS, exist_ok=True)
        with open(os.path.join(root + SYS, u_name), "w") as fh:
            fh.write(u_content)

    # 配置样例铺到 /usr/share/doc/<包名>/examples，仅供管理员参考，程序不读取
    if job.get("examples") and os.path.isdir(EXAMPLES):
        ex_dst = os.path.join(root, "usr/share/doc", job["name"], "examples")
        os.makedirs(ex_dst, exist_ok=True)
        for name in sorted(os.listdir(EXAMPLES)):
            src = os.path.join(EXAMPLES, name)
            dst = os.path.join(ex_dst, name)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)

    # maintainer script：随包 unit 在 postinst 里 enable + start，prerm 里 disable。
    # 这是 systemd 打包的标准做法（debhelper 的 dh_installsystemd 生成同样逻辑），
    # 避免新装后 unit 处于 disabled、重启不自启。
    if job.get("units"):
        units = " ".join(job["units"].keys())
        postinst = (
            "#!/bin/sh\n"
            "set -e\n"
            "case \"$1\" in\n"
            "  configure)\n"
            "    if command -v systemctl >/dev/null 2>&1; then\n"
            f"      systemctl enable {units}\n"
            f"      systemctl start {units}\n"
            "    fi\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n"
        )
        prerm = (
            "#!/bin/sh\n"
            "set -e\n"
            "case \"$1\" in\n"
            "  remove|deinstall)\n"
            "    if command -v systemctl >/dev/null 2>&1; then\n"
            f"      systemctl disable {units} || true\n"
            "    fi\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n"
        )
        for script, content in (("postinst", postinst), ("prerm", prerm)):
            path = os.path.join(root, "DEBIAN", script)
            with open(path, "w") as fh:
                fh.write(content)
            os.chmod(path, 0o755)

    for dirpath, dirs, _ in os.walk(root):
        for d in list(dirs):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(dirpath, d))

    ctrl = (
        f"Package: {job['name']}\n"
        f"Version: {job['ver']}\n"
        f"Architecture: all\n"
        f"Maintainer: nopass-agent <root@localhost>\n"
        f"Depends: {job['deps']}\n"
        f"Description: {job['desc']}\n"
    )
    with open(os.path.join(root, "DEBIAN/control"), "w") as fh:
        fh.write(ctrl)

    os.makedirs(OUT, exist_ok=True)
    deb = os.path.join(OUT, f"{job['name']}_{job['ver']}_all.deb")
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "--build", root, deb], check=True)
    print(f"built: {deb} ({os.path.getsize(deb)} bytes)")


def build_connectors():
    """把仓库 connectors/ 下的连接器插件目录打成独立deb。"""
    here = os.path.dirname(os.path.abspath(__file__))
    connectors_dir = os.environ.get(
        "NOPASS_CONNECTORS_DIR", os.path.join(os.path.dirname(here), "connectors")
    )
    if not os.path.isdir(connectors_dir):
        return []
    from build_plugin_deb import build_plugin_deb
    built = []
    for name in sorted(os.listdir(connectors_dir)):
        plugin_dir = os.path.join(connectors_dir, name)
        if not os.path.isfile(os.path.join(plugin_dir, "plugin.json")):
            continue
        deb = build_plugin_deb(plugin_dir, out_dir=OUT, version=VERSION)
        print(f"built: {deb}")
        built.append(deb)
    return built


def build_plugins():
    """按 packaging/plugins.json 清单构建插件deb，版本与本次主包一致。"""
    here = os.path.dirname(os.path.abspath(__file__))
    plugin_list = os.environ.get(
        "NOPASS_PLUGIN_LIST", os.path.join(here, "plugins.json")
    )
    if not os.path.isfile(plugin_list):
        return []
    from upstream_plugin import build_plugins_from_list
    built = build_plugins_from_list(
        plugin_list, OUT, VERSION,
        cache_dir=os.environ.get("NOPASS_PLUGIN_CACHE_DIR") or None,
    )
    for path in built:
        print(f"built: {path}")
    return built


if __name__ == "__main__":
    try:
        for item in JOBS:
            build(item)
        connectors = build_connectors()
        plugins = build_plugins()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    total = len(connectors) + len(plugins)
    if total:
        print(f"主体 + {total} 个插件包全部完成")
    else:
        print("主体包完成")
    sys.exit(0)
