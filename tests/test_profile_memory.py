"""按 profile 隔离的长期记忆回归：三张表结构、读写、整组替换、隔离、清除。"""
import os
import sqlite3
import stat
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

TMP = tempfile.mkdtemp()
DB = os.path.join(TMP, "memory.db")
os.environ["NOPASS_MEMORY_DB"] = DB

import profile_memory as PM
import orchestrator as O
import tool_registry as TR
import nopass_agent as PA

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


def call(profile, **args):
    return PM.handle_tool(args, {"profile": profile})


print("== 表结构与权限 ==")
st = PM.get_store()
tables = {r[0] for r in st.conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
check("建出三张长期记忆表",
      {"customer_businesses", "business_steps", "step_risks"} <= tables, tables)
cb_cols = {r[1] for r in st.conn.execute("PRAGMA table_info(customer_businesses)")}
bs_cols = {r[1] for r in st.conn.execute("PRAGMA table_info(business_steps)")}
sr_cols = {r[1] for r in st.conn.execute("PRAGMA table_info(step_risks)")}
check("customer_businesses 字段与 risk 对齐（隔离列换 profile）",
      {"profile", "business_name", "business_group", "business_process",
       "three_flow_graph", "three_flow_table", "roles", "stage",
       "business_mode", "risk_mode", "risk_solution", "updated_at"} <= cb_cols,
      cb_cols)
check("business_steps 字段与 risk 对齐",
      {"profile", "business_name", "step_no", "step_name", "carrier",
       "from_role", "to_role", "from_controllable", "to_controllable",
       "other_visible_roles", "from_multiple", "to_multiple"} <= bs_cols,
      bs_cols)
check("step_risks 字段与 risk 对齐",
      {"profile", "business_name", "step_id", "risk_name",
       "risk_scheme"} <= sr_cols, sr_cols)
check("数据库文件权限 600",
      stat.S_IMODE(os.stat(DB).st_mode) == 0o600,
      oct(stat.S_IMODE(os.stat(DB).st_mode)))

print("== 工具注册与过滤 ==")
check("BUILTIN_TOOLS 含 memory",
      "memory" in [t["function"]["name"] for t in PA.TOOLS],
      [t["function"]["name"] for t in PA.TOOLS])
check("AGENT_TOOLS 配 memory 才下发",
      [t["function"]["name"] for t in PA.configured_tools(
          {"AGENT_TOOLS": "use_skill,memory"})] == ["memory"]
      and PA.configured_tools({"AGENT_TOOLS": ""}) == [])
check("其他渠道默认不带 memory",
      "memory" not in [t["function"]["name"] for t in PA.configured_tools(
          {"AGENT_TOOLS": "use_skill"})])
import config as C
auto_env = C._auto_profile_env("AI_MODEL=m\nAGENT_ALLOW_SHELL=true\n"
                               "AGENT_TOOLS=use_skill\n")
check("自动创建 profile 默认追加 memory",
      "AGENT_TOOLS=use_skill,memory" in auto_env, auto_env)
auto_empty = C._auto_profile_env("AI_MODEL=m\n")
check("模板没写 AGENT_TOOLS 时自动创建也默认有 memory",
      "AGENT_TOOLS=memory" in auto_empty, auto_empty)
auto_dup = C._auto_profile_env("AGENT_TOOLS=use_skill, MEMORY\n")
check("模板已写 memory 时不重复追加",
      auto_dup.lower().split("agent_tools=")[1].split()[0].split(",").count("memory") == 1,
      auto_dup)
check("没有 profile 时拒绝读写",
      "没有 profile" in PM.handle_tool({"action": "get"}, {})
      and "没有 profile" in PM.handle_tool({"action": "clear"}, {"profile": " "}))

print("== 三张表写入与读取 ==")
pid_a, pid_b = "auto-aaaaaaaaaaaaaaaa", "auto-bbbbbbbbbbbbbbbb"
r = call(pid_a, action="save", business_name="跨境电商",
         business={"business_group": "交易", "business_process": "下单发货",
                   "three_flow_graph": "图", "three_flow_table": ["行1"],
                   "roles": ["买家", "卖家"], "business_mode": "跨境模式",
                   "stage": "D"},
         steps=[
             {"step_no": 2, "step_name": "发货", "carrier": 9, "from_role": "卖家",
              "to_role": "买家", "other_visible_roles": ["物流", "平台"],
              "from_controllable": "false"},
             {"step_no": 1, "step_name": "下单", "carrier": 2, "from_role": "买家",
              "to_role": "卖家", "from_controllable": True,
              "to_controllable": False, "other_visible_roles": ["平台"],
              "from_multiple": False, "to_multiple": True},
         ],
         risks=[
             {"step_id": 1, "risk_name": "坏账", "risk_scheme": "直接攻击导致"},
             {"step_id": 1, "risk_name": "伪钞", "risk_scheme": 3},
             {"step_id": 2, "risk_name": "劫货", "risk_scheme": "劫持"},
             {"step_id": 2, "risk_name": "未知", "risk_scheme": "随便写的"},
         ])
check("save 返回保存结果", "跨境电商" in r and "saved_business" in r, r)

biz = st.get_business(pid_a, "跨境电商")
check("业务级字段写入",
      biz and biz["business_group"] == "交易" and biz["business_mode"] == "跨境模式"
      and biz["stage"] == "D" and biz["three_flow_table"] == '["行1"]',
      biz)
steps = st.get_steps(pid_a, "跨境电商")
check("步骤按 step_no 排序并归一化",
      [s["step_no"] for s in steps] == [1, 2]
      and steps[0]["carrier"] == 2 and steps[1]["carrier"] == 0
      and steps[0]["from_controllable"] is True
      and steps[1]["from_controllable"] is False
      and steps[0]["other_visible_roles"] == ["平台"]
      and steps[1]["other_visible_roles"] == ["物流", "平台"]
      and steps[0]["to_multiple"] is True, steps)
risks = st.get_risks(pid_a, "跨境电商")
scheme = {(x["step_id"], x["risk_name"]): x["risk_scheme"] for x in risks}
check("风险枚举归一为 1/2/3/0",
      scheme == {(1, "坏账"): 1, (1, "伪钞"): 3, (2, "劫货"): 2, (2, "未知"): 0},
      scheme)

print("== get / 整组替换 / 分组风险 ==")
import json
got = json.loads(call(pid_a, action="get", business_name="跨境电商"))
check("get 返回三表内容",
      got["business"]["business_name"] == "跨境电商"
      and len(got["steps"]) == 2 and len(got["risks"]) == 4, got)
listed = json.loads(call(pid_a, action="get"))
check("get 省略 business_name 列出业务",
      [x["business_name"] for x in listed["businesses"]] == ["跨境电商"], listed)
call(pid_a, action="save", business_name="跨境电商",
     steps=[{"step_no": 1, "step_name": "新步骤", "carrier": 1}],
     risks=[{"step_id": 1, "risk_detail": [
         {"risk_name": "新风险", "risk_scheme": "伪造"},
     ]}])
check("steps/risks 再次 save 整组替换旧记录",
      [s["step_name"] for s in st.get_steps(pid_a, "跨境电商")] == ["新步骤"]
      and st.get_risks(pid_a, "跨境电商") ==
      [{"step_id": 1, "risk_name": "新风险", "risk_scheme": 3}],
      (st.get_steps(pid_a, "跨境电商"), st.get_risks(pid_a, "跨境电商")))

print("== 跨 profile 隔离 ==")
call(pid_b, action="save", business_name="跨境电商",
     business={"business_group": "B的业务"},
     steps=[{"step_no": 1, "step_name": "B步骤"}],
     risks=[{"step_id": 1, "risk_name": "B风险", "risk_scheme": 2}])
check("同业务名在不同 profile 互不影响",
      st.get_business(pid_a, "跨境电商")["business_group"] == "交易"
      and st.get_business(pid_b, "跨境电商")["business_group"] == "B的业务"
      and st.get_steps(pid_b, "跨境电商")[0]["step_name"] == "B步骤"
      and st.get_risks(pid_b, "跨境电商") ==
      [{"step_id": 1, "risk_name": "B风险", "risk_scheme": 2}])

print("== 删除与清除 ==")
call(pid_b, action="save", business_name="另一个业务")
r = json.loads(call(pid_b, action="delete", business_name="跨境电商"))
check("delete 删掉该业务三表记录，不波及其他业务",
      r["deleted_business"] == 1
      and st.get_business(pid_b, "跨境电商") is None
      and st.get_steps(pid_b, "跨境电商") == []
      and st.get_risks(pid_b, "跨境电商") == []
      and st.get_business(pid_b, "另一个业务") is not None, r)

print("== 通过工具注册表调用与清除记忆口令 ==")
reg = TR.default_registry()
okc, receipt = reg.call("memory", {"action": "save", "business_name": "工具写入",
                                   "business": {"stage": "C"}},
                        {"profile": pid_b})
check("注册表能调用 memory handler",
      okc and st.get_business(pid_b, "工具写入")["stage"] == "C", receipt)

# 清除口令不调模型
def _boom(*a, **kw):
    raise AssertionError("清除记忆不应调用模型")


old_chat = O.chat
O.chat = _boom
try:
    out = O.respond("清除记忆", {"profile": pid_b, "cfg": {}})
finally:
    O.chat = old_chat
check("说「清除记忆」直接清空当前 profile",
      out and out[0]["type"] == "text" and "已清除" in out[0]["text"]
      and st.list_businesses(pid_b) == []
      and st.get_business(pid_b, "工具写入") is None, out)
check("清除记忆不影响其他 profile",
      st.get_business(pid_a, "跨境电商") is not None)
check("clear_profile_memory 幂等且只清目标 profile",
      PM.clear_profile_memory(pid_a) and PM.clear_profile_memory(pid_a)
      and st.list_businesses(pid_a) == [])

print("== 打包清单 ==")
import importlib.util
spec = importlib.util.spec_from_file_location(
    "build_debs", os.path.join(os.path.dirname(HERE), "packaging", "build_debs.py"))
if spec is None or not os.path.isfile(spec.origin):
    spec = importlib.util.spec_from_file_location(
        "build_debs", "/opt/nopass-agent/build_debs.py")
bd = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(bd)
    core = next(j for j in bd.JOBS if j["name"] == "python3-nopass-agent")
    check("主体包包含 profile_memory.py", "profile_memory.py" in core["files"],
          core["files"])
except Exception as exc:
    check("打包清单可加载", False, repr(exc))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)