"""R8插件deb构建回归：目录校验、包元数据、安装路径与运行数据隔离。"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "agent_plugins.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(ROOT, "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

import agent_plugins as AP
import plugin_runtime as PR  # noqa: F401  确保运行时模块可导入

BUILDER = os.path.join(ROOT, "packaging", "build_plugin_deb.py")
ok = 0
bad = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        bad.append(name)
        print(f"  FAIL  {name}  {detail}")


def write(path, content, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    if mode:
        os.chmod(path, mode)


tmp = tempfile.mkdtemp(prefix="plugin-deb-test-")
plugin = os.path.join(tmp, "sample-plugin")
write(os.path.join(plugin, "plugin.json"), json.dumps({
    "$schema": AP.PLUGIN_SCHEMA,
    "name": "sample-plugin",
    "displayName": "示例插件",
    "version": "1.2.3",
    "description": "a sample\nplugin",
}))
write(os.path.join(plugin, "skills", "helper", "SKILL.md"),
      "---\nname: helper\ndescription: 示例技能\n---\n\n# Helper\n")
write(os.path.join(plugin, "scripts", "run.sh"), "#!/bin/sh\necho hi\n", 0o755)
write(os.path.join(plugin, "data.txt"), "x", 0o600)
out = os.path.join(tmp, "out")

print("== 插件deb构建 ==")
r = subprocess.run(
    [sys.executable, BUILDER, plugin, "--out", out],
    capture_output=True, text=True,
)
deb = os.path.join(out, "nopass-agent-plugin-sample-plugin_1.2.3_all.deb")
check("构建成功", r.returncode == 0 and os.path.isfile(deb),
      r.stdout + r.stderr)
if os.path.isfile(deb):
    def query(field):
        p = subprocess.run(["dpkg-deb", "-f", deb, field],
                           capture_output=True, text=True)
        return p.stdout.strip()
    check("包名按插件名生成",
          query("Package") == "nopass-agent-plugin-sample-plugin")
    check("版本取manifest", query("Version") == "1.2.3")
    check("架构与依赖",
          query("Architecture") == "all" and
          query("Depends") == "python3-nopass-agent")
    check("Description单行化", "\n" not in query("Description") and
          "示例插件" in query("Description"))
    listing = subprocess.run(["dpkg-deb", "-c", deb],
                             capture_output=True, text=True).stdout
    target = "./opt/nopass-agent/plugins/sample-plugin"
    check("安装到系统插件目录", target in listing, listing)
    check("包内不包含PLUGIN_DATA目录", "/var/lib/" not in listing, listing)
    check("脚本保持可执行",
          "rwxr-xr-x" in next((ln for ln in listing.splitlines()
                               if "scripts/run.sh" in ln), ""), listing)
    extract = os.path.join(tmp, "extract")
    subprocess.run(["dpkg-deb", "-x", deb, extract], check=True)
    installed = os.path.join(extract, target.lstrip("./"))
    loaded = AP.load_plugin(installed)
    check("解包后的插件可被加载器读取",
          list(loaded.skills) == ["helper"] and not loaded.issues,
          loaded.issues)

print("== 版本覆盖与非法输入 ==")
r2 = subprocess.run(
    [sys.executable, BUILDER, plugin, "--out", out, "--version", "1.2.4",
     "--arch", "amd64", "--depends", "python3-nopass-agent, python3-requests"],
    capture_output=True, text=True,
)
deb2 = os.path.join(out, "nopass-agent-plugin-sample-plugin_1.2.4_amd64.deb")
check("版本/架构/依赖可覆盖", r2.returncode == 0 and os.path.isfile(deb2),
      r2.stdout + r2.stderr)
r3 = subprocess.run(
    [sys.executable, BUILDER, plugin, "--out", out, "--version", "bad/ver"],
    capture_output=True, text=True,
)
check("非法版本号被拒绝", r3.returncode != 0, r3.stderr)
bad_plugin = os.path.join(tmp, "bad-plugin")
write(os.path.join(bad_plugin, "plugin.json"), json.dumps({
    "$schema": AP.PLUGIN_SCHEMA, "name": "bad-plugin", "version": "1.0.0",
}))
write(os.path.join(bad_plugin, "skills", "bad", "SKILL.md"),
      "---\nname: wrong\ndescription: x\n---\n")
r4 = subprocess.run([sys.executable, BUILDER, bad_plugin, "--out", out],
                    capture_output=True, text=True)
check("组件有问题的插件拒绝打包", r4.returncode != 0, r4.stderr)

print("== 仓库内置插件随主包版本打包 ==")
repo_out = os.path.join(tmp, "repo-out")
env = dict(os.environ,
           NOPASS_SRC=os.path.join(ROOT, "src"),
           NOPASS_OUT=repo_out,
           NOPASS_VER="9.9.9-1")
code = (
    "import shutil, sys\n"
    f"sys.path.insert(0, {os.path.join(ROOT, 'packaging')!r})\n"
    "import build_debs\n"
    "try:\n"
    "    print('\\n'.join(build_debs.build_plugins()))\n"
    "finally:\n"
    "    shutil.rmtree(build_debs.WORK, ignore_errors=True)\n"
)
r5 = subprocess.run([sys.executable, "-c", code], env=env,
                    capture_output=True, text=True)
repo_deb = os.path.join(
    repo_out, "nopass-agent-plugin-anti-cheating-assistant_9.9.9-1_all.deb")
check("仓库内置插件按主包版本构建",
      r5.returncode == 0 and os.path.isfile(repo_deb),
      r5.stdout + r5.stderr)
if os.path.isfile(repo_deb):
    version = subprocess.run(
        ["dpkg-deb", "-f", repo_deb, "Version"],
        capture_output=True, text=True).stdout.strip()
    check("内置插件deb版本与主包一致", version == "9.9.9-1", version)
    extract = os.path.join(tmp, "repo-extract")
    subprocess.run(["dpkg-deb", "-x", repo_deb, extract], check=True)
    installed = os.path.join(
        extract, "opt/nopass-agent/plugins/anti-cheating-assistant")
    loaded = AP.load_plugin(installed)
    check("内置插件解包后加载正常且组件无问题",
          loaded.name == "anti-cheating-assistant"
          and list(loaded.skills) == ["anti-cheating-assistant"]
          and set(loaded.mcp_servers) == {"rag"}
          and not loaded.issues, loaded.issues)

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("FAIL: " + ", ".join(bad))
    sys.exit(1)
