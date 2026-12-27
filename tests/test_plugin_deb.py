"""R8插件deb构建回归：目录校验、包元数据、安装路径与运行数据隔离。"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import zipfile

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

print("== anti-cheating-assistant打包配方 ==")
recipe_path = os.path.join(
    ROOT, "packaging", "plugins", "anti-cheating-assistant.py")
spec = importlib.util.spec_from_file_location("ac_recipe", recipe_path)
recipe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recipe)
check("配方锁定上游Release与摘要",
      recipe.UPSTREAM_URL.endswith(
          "/releases/download/v1.0.0/"
          "anti-cheating-assistant-agent-plugins-1.0.0.zip")
      and recipe.UPSTREAM_SHA256 ==
      "0fbfc539c06f042cc247922b4b2b5c0db940c21f1c7aa60ee547e40636b49785",
      (recipe.UPSTREAM_URL, recipe.UPSTREAM_SHA256))

upstream_zip = os.path.join(tmp, "upstream.zip")
with zipfile.ZipFile(upstream_zip, "w") as zf:
    zf.writestr("plugin.json", json.dumps({
        "$schema": AP.PLUGIN_SCHEMA,
        "name": "anti-cheating-assistant",
        "displayName": "风控助手",
        "version": "1.0.0",
        "description": "demo upstream package",
    }))
    zf.writestr("skills/anti-cheating-assistant/SKILL.md",
                "---\nname: anti-cheating-assistant\ndescription: demo\n---\n\n# demo\n")
    zf.writestr("mcp.json", json.dumps({
        "$schema": AP.MCP_SCHEMA,
        "mcpServers": {"rag": {
            "type": "streamable-http",
            "url": "https://mcp.hdconsultatio.com/mcp",
        }},
    }))
with open(upstream_zip, "rb") as fh:
    upstream_sha = hashlib.sha256(fh.read()).hexdigest()
recipe_out = os.path.join(tmp, "recipe-out")
deb = recipe.build_from_zip(upstream_zip, upstream_sha, recipe_out, "9.9.9-1")
repo_deb = os.path.join(
    recipe_out, "nopass-agent-plugin-anti-cheating-assistant_9.9.9-1_all.deb")
check("配方按主包版本构建插件deb",
      os.path.isfile(deb) and deb == repo_deb, deb)
version = subprocess.run(
    ["dpkg-deb", "-f", repo_deb, "Version"],
    capture_output=True, text=True).stdout.strip()
check("配方产物版本与主包一致", version == "9.9.9-1", version)
extract = os.path.join(tmp, "recipe-extract")
subprocess.run(["dpkg-deb", "-x", repo_deb, extract], check=True)
installed = os.path.join(
    extract, "opt/nopass-agent/plugins/anti-cheating-assistant")
loaded = AP.load_plugin(installed)
check("配方产物可被加载器读取",
      loaded.name == "anti-cheating-assistant"
      and list(loaded.skills) == ["anti-cheating-assistant"]
      and set(loaded.mcp_servers) == {"rag"}
      and not loaded.issues, loaded.issues)
try:
    recipe.build_from_zip(upstream_zip, "0" * 64, recipe_out, "9.9.9-1")
    check("配方拒绝摘要不符的上游zip", False)
except SystemExit as exc:
    check("配方拒绝摘要不符的上游zip", "sha256不符" in str(exc), str(exc))

evil_zip = os.path.join(tmp, "evil.zip")
with zipfile.ZipFile(evil_zip, "w") as zf:
    zf.writestr("../escape.txt", "x")
with open(evil_zip, "rb") as fh:
    evil_sha = hashlib.sha256(fh.read()).hexdigest()
try:
    recipe.build_from_zip(evil_zip, evil_sha, recipe_out, "9.9.9-1")
    check("配方拒绝路径逃逸的上游zip", False)
except SystemExit as exc:
    check("配方拒绝路径逃逸的上游zip", "逃逸" in str(exc), str(exc))

print("== build_debs执行插件配方 ==")
fake_recipes = os.path.join(tmp, "recipes")
write(os.path.join(fake_recipes, "demo.py"), """\
import argparse, os
p = argparse.ArgumentParser()
p.add_argument("--out")
p.add_argument("--version")
a = p.parse_args()
os.makedirs(a.out, exist_ok=True)
path = os.path.join(a.out, f"nopass-agent-plugin-demo_{a.version}_all.deb")
open(path, "w").write("fake")
print("built: " + path)
""")
recipe_out2 = os.path.join(tmp, "orchestrated-out")
env = dict(os.environ, NOPASS_PLUGIN_RECIPES=fake_recipes,
           NOPASS_OUT=recipe_out2, NOPASS_VER="9.9.9-2")
code = (
    "import shutil, sys\n"
    f"sys.path.insert(0, {os.path.join(ROOT, 'packaging')!r})\n"
    "import build_debs\n"
    "try:\n"
    "    print('\\n'.join(build_debs.build_plugins()))\n"
    "finally:\n"
    "    shutil.rmtree(build_debs.WORK, ignore_errors=True)\n"
)
r6 = subprocess.run([sys.executable, "-c", code], env=env,
                    capture_output=True, text=True)
demo_deb = os.path.join(
    recipe_out2, "nopass-agent-plugin-demo_9.9.9-2_all.deb")
check("build_debs执行配方并传入主包版本",
      r6.returncode == 0 and os.path.isfile(demo_deb)
      and demo_deb in r6.stdout, r6.stdout + r6.stderr)

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("FAIL: " + ", ".join(bad))
    sys.exit(1)
