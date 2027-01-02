"""事件命名规范回归：事件名只表示阶段/动作，渠道/组件/结果/原因都放字段。"""
import ast
import collections
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")

CATALOG = {
    # 入站与派发
    "inbound_received", "inbound_normalized", "inbound_verify", "inbound_enrich",
    "inbound_event", "dispatch_result",
    # 会话编排与模型
    "turn_start", "turn_end", "tool_call", "llm_http", "llm_config",
    # 出站
    "outbound_result", "outbound_action", "cli_deliver",
    # 服务与配置
    "service_lifecycle", "service_config", "channel_auth",
    "config_profile_auto_create", "config_profile_delete",
    # 编排层组件与失败
    "orchestrator_component", "orchestrator_choice", "orchestrator_result",
    # 插件、MCP、任务与错误
    "plugin_lifecycle", "mcp_transport", "mcp_tool_registry", "job_run", "error",
}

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


counts = collections.Counter()
dynamic = []
for path in sorted(glob.glob(os.path.join(SRC, "*.py"))):
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "log_event" and node.args):
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                counts[arg.value] += 1
            else:
                dynamic.append((os.path.basename(path), node.lineno))

check("log_event 的事件名均为静态字面量", not dynamic, dynamic)
unknown = sorted(set(counts) - CATALOG)
missing = sorted(CATALOG - set(counts))
check("事件名全部在统一清单内", not unknown, unknown)
check("清单内每个事件都有调用点", not missing, missing)
legacy_like = sorted(
    name for name in counts
    if any(name.startswith(p) for p in (
        "feishu_", "wecom_", "wechat_", "dingtalk_", "nopass_run_",
        "receive_", "mcp_stdio_", "mcp_sse_", "model_", "plugin_init_",
        "plugin_skipped", "profile_memory_"))
    or any(s in name for s in ("_failed", "_exception", "_finished", "_missing"))
)
check("事件名不携带渠道、结果或错误类型", not legacy_like, legacy_like)
print(f"\n{ok} passed, {len(bad)} failed; {len(counts)} events / {sum(counts.values())} calls")
sys.exit(1 if bad else 0)
