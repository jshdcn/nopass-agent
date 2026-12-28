"""端到端：真实主进程 + 本地假模型服务，验证 skill 激活与脚本执行链路。

不依赖真实模型/外网：假 OpenAI 服务按请求轮次驱动
use_skill -> probe(绝对路径脚本) -> 最终回复。
本机容器无 systemd 时 probe 沙箱边界由单测覆盖，这里把 _sandbox_shell
替换为真实 subprocess 执行，重点验证：技能目录是否随激活返回、模型能否
据此拼出脚本绝对路径、脚本是否真的被执行且输出回喂模型。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
INSTALLED = "/opt/nopass-agent"
SRC = INSTALLED if os.path.isfile(os.path.join(INSTALLED, "plugin_runtime.py")) else os.path.join(REPO, "src")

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


root = tempfile.mkdtemp(prefix="skill-e2e-")
server = None
try:
    plugins = os.path.join(root, "plugins")
    profiles = os.path.join(root, "profiles")
    os.makedirs(profiles)
    plugin = os.path.join(plugins, "e2e-plugin")
    skill = os.path.join(plugin, "skills", "demo-skill")
    os.makedirs(os.path.join(skill, "scripts"))
    with open(os.path.join(plugin, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump({"$schema": "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json",
                   "name": "e2e-plugin", "version": "1.0.0", "description": "e2e"}, fh)
    with open(os.path.join(skill, "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write("---\nname: demo-skill\ndescription: 端到端演示技能\n---\n\n"
                 "# Demo\nSECRET_SKILL_BODY\n\n"
                 "运行脚本：`python3 scripts/hello.py --name <名字> --out <文件>`\n")
    with open(os.path.join(skill, "scripts", "hello.py"), "w", encoding="utf-8") as fh:
        fh.write("import argparse, pathlib\n"
                 "p=argparse.ArgumentParser(); p.add_argument('--name'); p.add_argument('--out')\n"
                 "a=p.parse_args()\n"
                 "print('SCRIPT_OK:'+a.name)\n"
                 "if a.out: pathlib.Path(a.out).write_text('EXECUTED:'+a.name, encoding='utf-8')\n")
    marker = os.path.join(root, "marker.txt")
    state = {"requests": [], "dir": None, "tool_results": [], "tools_seen": [], "errors": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                state["requests"].append(req)
                msgs = req.get("messages") or []
                tools = [t.get("function", {}).get("name") for t in (req.get("tools") or [])]
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                state["tools_seen"].append(tools)
                if not tool_msgs:
                    sys_prompt = msgs[0].get("content", "") if msgs else ""
                    if "demo-skill" not in sys_prompt:
                        state["errors"].append("首次系统提示缺技能索引")
                    if "SECRET_SKILL_BODY" in sys_prompt:
                        state["errors"].append("首次系统提示泄漏了SKILL.md正文")
                    if not ("use_skill" in tools and "probe" in tools):
                        state["errors"].append(f"工具列表异常：{tools}")
                    msg = {"role": "assistant", "content": "", "tool_calls": [{
                        "id": "call_skill", "type": "function",
                        "function": {"name": "use_skill",
                                     "arguments": json.dumps({"name": "demo-skill"})}}]}
                elif len(tool_msgs) == 1:
                    act = tool_msgs[0].get("content", "")
                    if '<skill_content name="demo-skill">' not in act:
                        state["errors"].append("激活返回缺skill_content包装")
                    if "<skill_resources>" not in act or "<file>scripts/hello.py</file>" not in act:
                        state["errors"].append("激活返回缺skill_resources清单")
                    match = re.search(r"Skill directory: (\S+)", act)
                    if not match:
                        state["errors"].append("激活返回缺Skill directory")
                        directory = skill
                    else:
                        directory = match.group(1)
                        state["dir"] = directory
                    cmd = f"python3 {directory}/scripts/hello.py --name 端到端 --out {marker}"
                    msg = {"role": "assistant", "content": "", "tool_calls": [{
                        "id": "call_probe", "type": "function",
                        "function": {"name": "probe",
                                     "arguments": json.dumps({"command": cmd})}}]}
                else:
                    state["tool_results"] = [t.get("content", "") for t in tool_msgs]
                    final = ("端到端完成：SCRIPT_OK:端到端"
                             if os.path.exists(marker) else "脚本未执行")
                    msg = {"role": "assistant", "content": final}
                body = json.dumps({"choices": [{"message": msg}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:  # 返回错误而不是让假服务线程静默挂掉
                state["errors"].append(f"假模型服务异常：{exc}")
                body = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with open(os.path.join(profiles, "e2e.env"), "w", encoding="utf-8") as fh:
        fh.write(f"AI_BASE_URL=http://127.0.0.1:{port}/v1\nAI_API_KEY=test\nAI_MODEL=fake\n"
                 "AGENT_TOOLS=probe\nAGENT_PLUGINS=e2e-plugin\n")
    wrapper = os.path.join(root, "wrapper.py")
    with open(wrapper, "w", encoding="utf-8") as fh:
        fh.write(f'''import subprocess, sys
sys.path.insert(0, {SRC!r})
import config, plugin_runtime as PR, nopass_agent as PA, orchestrator as OR
config.PROFILES_DIR = {profiles!r}
PR.DEFAULT_PLUGIN_DIR = {plugins!r}
PR.DEFAULT_PLUGIN_DATA_DIR = {os.path.join(root, "data")!r}
def fake_sandbox(argv, ctx):
    try:
        run = subprocess.run(argv, capture_output=True, text=True, timeout=10, cwd="/tmp")
    except Exception as exc:
        return "执行失败：" + str(exc)
    return (run.stdout + (run.stderr or "")) or ("（退出码 %s）" % run.returncode)
PA._sandbox_shell = fake_sandbox
OR._sandbox_shell = fake_sandbox
sys.argv = ["nopass_agent.py", "--profile", "e2e"]
raise SystemExit(PA.main() or 0)
''')
    env = dict(os.environ)
    for key in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL"):
        env.pop(key, None)
    proc = subprocess.run([sys.executable, wrapper], input="请用 demo-skill 跑一下脚本\n",
                          text=True, capture_output=True, timeout=30, env=env)
    server.shutdown()
    server = None

    print("== 端到端链路 ==")
    check("主进程正常退出", proc.returncode == 0, proc.stderr[-500:])
    check("恰好3次模型请求", len(state["requests"]) == 3, len(state["requests"]))
    check("每轮都向模型提供use_skill与probe",
          all("use_skill" in names and "probe" in names for names in state["tools_seen"]),
          state["tools_seen"])
    check("假模型服务无断言错误", not state["errors"], state["errors"])
    check("首次系统提示只有索引、无正文",
          "demo-skill" in state["requests"][0]["messages"][0]["content"] and
          "SECRET_SKILL_BODY" not in state["requests"][0]["messages"][0]["content"])
    check("use_skill返回绝对技能目录", state["dir"] == skill, state["dir"])
    check("模型据目录拼命令并真正执行脚本",
          os.path.exists(marker) and open(marker, encoding="utf-8").read() == "EXECUTED:端到端",
          marker)
    check("脚本输出回喂模型",
          any("SCRIPT_OK:端到端" in text for text in state["tool_results"]),
          state["tool_results"])
    check("最终回复包含脚本执行结果",
          "端到端完成：SCRIPT_OK:端到端" in proc.stdout, proc.stdout)
finally:
    if server is not None:
        server.shutdown()
    shutil.rmtree(root, ignore_errors=True)

print(f"通过 {ok} 项，失败 {len(bad)} 项")
sys.exit(1 if bad else 0)
