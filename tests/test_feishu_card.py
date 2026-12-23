"""飞书确认卡片的离线回归：纯函数，不连任何渠道、不依赖 SDK。"""
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
# 实装后自有代码在 /opt/nopass-agent；CI 先 dpkg -i 再跑测试，优先从安装布局导入，
# 本地未安装时回退到仓库 src/。
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    sys.modules["config"] = _stub

import feishu_card as C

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


ACTION = {
    "type": "confirm", "id": "abc123", "text": "/sys echo hi",
    "yes": "确认执行", "no": "取消",
}

print("== 卡片构造 ==")
raw = C.build_confirm_card(ACTION)
card = json.loads(raw)
check("产出合法 JSON", isinstance(card, dict))
check("命令正文在卡片文案里", "/sys echo hi" in json.dumps(card, ensure_ascii=False))
actions = card["elements"][1]["actions"]
check("两个按钮", len(actions) == 2, actions)
check("按钮文案来自动作", actions[0]["text"]["content"] == "确认执行"
      and actions[1]["text"]["content"] == "取消", actions)
check("yes 按钮带 accept=yes", actions[0]["value"] == {"pid": "abc123", "accept": "yes"},
      actions[0])
check("no 按钮带 accept=no", actions[1]["value"] == {"pid": "abc123", "accept": "no"},
      actions[1])
check("按钮 value 不含命令正文",
      all("echo" not in json.dumps(b["value"]) for b in actions), actions)

print("== 回传解析：dict value ==")
class Ev:
    def __init__(self, value):
        self.action = types.SimpleNamespace(value=value)

def evt(value):
    return types.SimpleNamespace(event=Ev(value))

pid, accept = C.parse_card_action(evt({"pid": "abc123", "accept": "yes"}))
check("yes 解析为 (pid, True)", pid == "abc123" and accept is True, (pid, accept))
pid, accept = C.parse_card_action(evt({"pid": "abc123", "accept": "no"}))
check("no 解析为 (pid, False)", pid == "abc123" and accept is False, (pid, accept))

print("== 回传解析：JSON 字符串 value ==")
pid, accept = C.parse_card_action(evt('{"pid": "xyz", "accept": "yes"}'))
check("字符串 value 可解析", pid == "xyz" and accept is True, (pid, accept))

print("== 回传解析：异常输入 ==")
for name, val in [
    ("空 value", None),
    ("无 pid", {"accept": "yes"}),
    ("pid 非字符串", {"pid": 123, "accept": "yes"}),
    ("坏 JSON 字符串", "{bad"),
]:
    got = C.parse_card_action(evt(val))
    check(name + " 返回 (None, False)", got == (None, False), got)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
