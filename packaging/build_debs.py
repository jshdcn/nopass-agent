#!/usr/bin/env python3
"""nopass-agent 五包打包器：主体 1 + 连接器 4。

只打包，不安装，全程不调用 pip / apt install：
  - 三个上游 SDK 以其官方发布物（wheel）原样取用：按 sha256 校验后解包，
    直接铺进对应连接器的 /usr/lib/python3/dist-packages，包体自带、部署机
    不需要联网也不需要 pip。
  - Depends 只写 Ubuntu 仓库里真实存在的 python3-* 包名，不再出现自造包名。

上游 SDK 的版本、来源 URL 与 sha256 记在 nopass-agent/third_party/README.md；
换版本时同步改下面的 THIRD_PARTY 表，校验不通过会直接失败。

环境变量：
  NOPASS_SRC     源码目录，默认 /opt/nopass-agent；从仓库打包时指到 ./src
  NOPASS_OUT     产物目录，默认 /tmp
  NOPASS_WHEELS  上游 wheel 缓存目录，默认 <本脚本>/../third_party
  NOPASS_VER     显式指定正式版本号（如 0.1.0-2）；缺省走开发快照号
                 BASE_VER~dev.UTC时间(YYYYMMDDHHMMSS).短哈希，低于即将发布的 BASE_VER 且高于
                 上一个正式版，保证后打的快照号更大、可回溯提交
  NOPASS_PLUGIN_SOURCE 插件来源指针，默认 packaging/plugins-source.json；
                 只写插件仓库owner/name与Release tag，不记录插件版本与摘要
  NOPASS_PLUGIN_MARKETPLACE 直指插件清单（URL或本地文件），优先于来源指针，
                 离线或复现某次构建时用
  NOPASS_PLUGINS 置0表示本轮不打插件包（仅在明确不要插件时使用）
  NOPASS_PLUGIN_CACHE_DIR 可选上游插件zip缓存目录，存在与asset同名的文件时直接使用

插件包打哪些插件、打哪个版本，由插件仓库build-plugins产出的
.nopass-plugin/marketplace.json（插件集合、版本、zip与sha256）决定，
本仓库不写死；清单取不到或任一项打不出来即整轮中止。

已知取舍：lark-oapi 1.7.1 的元数据声明 websockets<16，而 Ubuntu 26.10 只有
16.0。实测（websockets 16.0 + lark-oapi 1.7.1）import lark_oapi.ws.client 正常，
WebSocketClientProtocol 仍在、仅抛 DeprecationWarning；真实握手与重连未验证。
"""
import datetime
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

# 当前上游基线版本；同一个上游重打（打包修复、上游未变）时只增修订号。
BASE_VER = "0.3.1"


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
DIST = "/usr/lib/python3/dist-packages"
OUT = os.environ.get("NOPASS_OUT", "/tmp")
# 本次实产插件清单：由插件构建阶段写出，主体包原样内嵌，
# 主干引用的插件版本以这里记录的实产版本为准，不手抄上游源码里的声明版本。
PLUGIN_MANIFEST = os.path.join(OUT, "plugins.manifest.json")
WHEELS = os.path.abspath(os.environ.get(
    "NOPASS_WHEELS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "third_party"),
))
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

# 上游 SDK：官方发布物原样取用，只校验、不改代码
THIRD_PARTY = {
    "lark_oapi": {
        "wheel": "lark_oapi-1.7.1-py3-none-any.whl",
        "sha256": "16945576a8c783a10e50911c00e421c1212fde3a76b2c2a6a4879b8606c1af8f",
        "url": ("https://files.pythonhosted.org/packages/a5/32/"
                "3650ba9230ade1245fa8d6021c9fe8febd27c9b5fdec78ffa465dbbc962e/"
                "lark_oapi-1.7.1-py3-none-any.whl"),
        "upstream": "lark-oapi 1.7.1 (飞书官方 larksuite/oapi-sdk-python, MIT)",
    },
    "dingtalk_stream": {
        "wheel": "dingtalk_stream-0.24.3-py3-none-any.whl",
        "sha256": "2160403656985962878bf60cdf5adf41619f21067348e06f07a7c7eebf5943ad",
        "url": ("https://files.pythonhosted.org/packages/4c/44/"
                "102dede3f371277598df6aa9725b82e3add068c729333c7a5dbc12764579/"
                "dingtalk_stream-0.24.3-py3-none-any.whl"),
        "upstream": "dingtalk-stream 0.24.3 (钉钉官方 open-dingtalk/dingtalk-stream-sdk-python, MIT)",
    },
    "wecom_aibot": {
        "wheel": "wecom_aibot_python_sdk-1.0.2-py3-none-any.whl",
        "sha256": "03df207c72021157506647cd9f4ee51b865a7f37d3b5df7f7af1b1c7e677db84",
        "url": ("https://files.pythonhosted.org/packages/ee/39/"
                "f2fab475f15d5bf596c4fa998ddd321b1400bcc6ae2e73d3e935db939379/"
                "wecom_aibot_python_sdk-1.0.2-py3-none-any.whl"),
        "upstream": "wecom-aibot-python-sdk 1.0.2 (企业微信智能机器人长连接 SDK, MIT)",
    },
}

UNIT_TEMPLATE = """[Unit]
Description=nopass-agent ({desc})
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
WorkingDirectory={opt}
{condition}ExecStart=/usr/bin/python3 {script}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def _gate(channel):
    """MODE=webhook 时让 systemd 跳过常驻连接器进程。

    ExecCondition 需要 systemd 243+（1-254 视为条件不满足，unit 记为
    conditioned 而非 failed，不会触发 Restart）。
    """
    return (f"ExecCondition=/usr/bin/python3 {OPT}/connector_gate.py "
            f"{channel}\n")

JOBS = [
    {
        "name": "python3-nopass-agent",
        "deps": "python3, python3-dotenv, python3-requests",
        "desc": "nopass-agent core (chat + /sys commands + cron runner)",
        "files": ["nopass_agent.py", "config.py", "nopass_run.py", "deliver.py",
                  "endpoints.py", "receive.py", "logx.py",
                  "orchestrator.py", "dedup.py", "agent_plugins.py", "tool_registry.py",
                  "mcp_client.py", "agent_skills.py", "plugin_runtime.py",
                  "profile_memory.py", "webhook_adapter.py", "connector_gate.py"],
        "units": {"nopass-agent-receive.service": UNIT_TEMPLATE.format(
            desc="Unified HTTP ingress", opt=OPT, script="receive.py",
            condition="")},
        "examples": True,
        "bins": {"/usr/bin/nopass-run": (
            "#!/usr/bin/python3\n"
            "import sys\n"
            "sys.path.insert(0, \"/opt/nopass-agent\")\n"
            "from nopass_run import main\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )},
    },
    {
        "name": "python3-nopass-agent-connector-wecom",
        "deps": ("python3-nopass-agent (= {ver}), python3-aiohttp, "
                 "python3-websockets, python3-pyee, python3-cryptography, "
                 "python3-certifi, python3-dotenv"),
        "desc": "WeCom AIBot long-connection / HTTP callback adapter (vendored aibot)",
        "files": ["wecom_aibot_server.py", "wecom_card.py", "wecom_webhook.py"],
        "units": {"nopass-agent.service": UNIT_TEMPLATE.format(
            desc="WeCom aibot long connection", opt=OPT, script="wecom_aibot_server.py",
            condition=_gate("wecom"))},
        "vendor": ["wecom_aibot"],
    },
    {
        "name": "python3-nopass-agent-connector-dingtalk",
        "deps": ("python3-nopass-agent (= {ver}), python3-aiohttp, "
                 "python3-websockets, python3-requests, python3-dotenv"),
        "desc": "DingTalk Stream / HTTP callback adapter (vendored dingtalk_stream)",
        "files": ["dingtalk_stream_server.py", "dingtalk_webhook.py"],
        "units": {"nopass-agent-dingtalk.service": UNIT_TEMPLATE.format(
            desc="DingTalk Stream bot", opt=OPT, script="dingtalk_stream_server.py",
            condition=_gate("dingtalk"))},
        "vendor": ["dingtalk_stream"],
    },
    {
        "name": "python3-nopass-agent-connector-feishu",
        "deps": ("python3-nopass-agent (= {ver}), python3-httpx, "
                 "python3-requests, python3-requests-toolbelt, "
                 "python3-pycryptodome, python3-cryptography, "
                 "python3-websockets, python3-dotenv"),
        "desc": "Feishu connector (WebSocket / Webhook, vendored lark_oapi)",
        "files": ["feishu_ws_server.py", "feishu_card.py", "feishu_webhook.py"],
        "units": {"nopass-agent-feishu.service": UNIT_TEMPLATE.format(
            desc="Feishu long connection", opt=OPT, script="feishu_ws_server.py",
            condition=_gate("feishu"))},
        "vendor": ["lark_oapi"],
        # lark_oapi/core/utils/decryptor.py 硬写 from Crypto.Cipher import AES，
        # 而 Debian/Ubuntu 的 python3-pycryptodome 只提供 Cryptodome 命名空间。
        # 一个相对符号链接即可，不改上游一行代码。
        "symlinks": {f"{DIST}/Crypto": "Cryptodome"},
    },
    {
        "name": "python3-nopass-agent-connector-wechat-service",
        "deps": ("python3-nopass-agent (= {ver}), python3-requests, "
                 "python3-cryptography, python3-dotenv"),
        "desc": "WeChat service account adapter (callback webhook)",
        "files": ["wechat_service_server.py", "wxcrypto.py"],
        "units": {"nopass-agent-wechat-service.service": UNIT_TEMPLATE.format(
            desc="WeChat service account webhook", opt=OPT,
            script="wechat_service_server.py", condition="")},
    },
]

_UNPACKED = {}


def fetch_wheel(key):
    """取上游 wheel：本地缓存优先，缺失则下载并校验 sha256。不调用 pip。"""
    spec = THIRD_PARTY[key]
    os.makedirs(WHEELS, exist_ok=True)
    path = os.path.join(WHEELS, spec["wheel"])

    def digest(p):
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    if not os.path.exists(path):
        print(f"fetch: {spec['wheel']}")
        part = path + ".part"
        urllib.request.urlretrieve(spec["url"], part)
        got = digest(part)
        if got != spec["sha256"]:
            os.remove(part)
            raise SystemExit(f"{spec['wheel']}: sha256 不符，期望 {spec['sha256']}，实际 {got}")
        os.replace(part, path)

    got = digest(path)
    if got != spec["sha256"]:
        raise SystemExit(f"{spec['wheel']}: 缓存文件 sha256 不符，实际 {got}；删掉重下")
    return path


def vendor_dir(key):
    if key in _UNPACKED:
        return _UNPACKED[key]
    dest = os.path.join(WORK, "wheels", THIRD_PARTY[key]["wheel"][:-4])
    with zipfile.ZipFile(fetch_wheel(key)) as zf:
        zf.extractall(dest)
    _UNPACKED[key] = dest
    return dest


def find_license(root):
    for pattern in ("LICENSE*", "COPYING*", "*/LICENSE*", "*/*/LICENSE*"):
        for hit in sorted(glob.glob(os.path.join(root, pattern))):
            if os.path.isfile(hit):
                return hit
    return None


def copyright_text(job):
    lines = [
        f"{job['name']} {job['ver']}",
        "Maintained-by: nopass-agent <root@localhost>",
        "",
        "本包内含以下上游开源组件，原样打包，未修改源码：",
        "",
    ]
    for key in job.get("vendor", []):
        spec = THIRD_PARTY[key]
        lines += [
            f"  {spec['upstream']}",
            f"    wheel:   {spec['wheel']}",
            f"    sha256:  {spec['sha256']}",
            f"    source:  {spec['url']}",
            "    license: MIT",
            "",
        ]
    body = []
    for key in job.get("vendor", []):
        lic = find_license(vendor_dir(key))
        if lic:
            with open(lic, encoding="utf-8", errors="replace") as fh:
                body.append(f"----- {os.path.basename(lic)} ({THIRD_PARTY[key]['wheel']}) -----")
                body.append(fh.read().strip())
                body.append("")
    return "\n".join(lines) + "\n" + "\n".join(body)


def embed_plugin_manifest(root):
    """把本次实产插件清单铺进主体包，供主干引用插件的实际版本。"""
    if not os.path.isfile(PLUGIN_MANIFEST):
        return
    dst = os.path.join(root + OPT, "plugins.manifest.json")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(PLUGIN_MANIFEST, dst)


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

    # 主体包内嵌本次实产插件清单（插件先构建，清单已就位）
    if job["name"] == "python3-nopass-agent":
        embed_plugin_manifest(root)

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
            shutil.copy2(os.path.join(EXAMPLES, name), os.path.join(ex_dst, name))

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

    # 上游 SDK 载荷：整个 wheel 解包后铺进 dist-packages（含 .dist-info，保留版本元数据）
    for key in job.get("vendor", []):
        src_dir = vendor_dir(key)
        dst_dir = os.path.join(root + DIST)
        os.makedirs(dst_dir, exist_ok=True)
        for entry in sorted(os.listdir(src_dir)):
            if entry.endswith(".data"):
                continue
            s = os.path.join(src_dir, entry)
            d = os.path.join(dst_dir, entry)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            else:
                shutil.copy2(s, d)

    for link, target in job.get("symlinks", {}).items():
        full = root + link
        os.makedirs(os.path.dirname(full), exist_ok=True)
        os.symlink(target, full)

    if job.get("vendor"):
        doc = os.path.join(root, "usr/share/doc", job["name"])
        os.makedirs(doc, exist_ok=True)
        with open(os.path.join(doc, "copyright"), "w") as fh:
            fh.write(copyright_text(job))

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


def build_plugins():
    """按插件仓库的市场清单构建插件deb，版本与本次主包一致。

    插件先于主体构建：清单取不到、或任一插件打不出来就中止，主体与
    连接器包都不产出，由调用方（人工或流水线）先把插件问题处理掉。
    同时把本次实产清单写到 OUT/plugins.manifest.json，主体包原样内嵌。
    """
    if os.environ.get("NOPASS_PLUGINS", "").strip() in ("0", "false", "no"):
        print("跳过插件打包（NOPASS_PLUGINS=0）")
        return []
    from upstream_plugin import (
        build_plugins_from_marketplace, load_source)
    here = os.path.dirname(os.path.abspath(__file__))
    source = None
    marketplace_target = os.environ.get("NOPASS_PLUGIN_MARKETPLACE", "").strip()
    if not marketplace_target:
        source_path = os.environ.get("NOPASS_PLUGIN_SOURCE") or os.path.join(
            here, "plugins-source.json")
        source = load_source(source_path)
        marketplace_target = source["marketplace_url"]
    built = build_plugins_from_marketplace(
        marketplace_target, OUT, VERSION,
        cache_dir=os.environ.get("NOPASS_PLUGIN_CACHE_DIR") or None,
        manifest_path=PLUGIN_MANIFEST,
        source=source,
    )
    for path in built:
        print(f"built: {path}")
    return built


if __name__ == "__main__":
    try:
        plugins = build_plugins()
        for item in JOBS:
            build(item)
    finally:
        # 无论成功失败都清掉临时目录，避免每次打包在磁盘上遗留约 100M
        shutil.rmtree(WORK, ignore_errors=True)
    if plugins:
        print(f"{len(plugins)} 个插件包 + 五包全部完成")
    else:
        print("五包全部完成")
    sys.exit(0)
