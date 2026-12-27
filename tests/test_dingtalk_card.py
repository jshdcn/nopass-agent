"""钉钉确认卡片的离线回归：纯函数，不连任何渠道、不依赖 SDK。"""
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

import dingtalk_card as C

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
card = C.build_confirm_card(ACTION)
check("产出 dict", isinstance(card, dict))
check("命令正文在卡片文案里", "/sys echo hi" in json.dumps(card, ensure_ascii=False))
actions = card["contents"][1]["actions"]
check("两个按钮", len(actions) == 2, actions)
check("按钮文案来自动作", actions[0]["label"]["text"] == "确认执行"
      and actions[1]["label"]["text"] == "取消", actions)
check("yes 按钮 id 带前缀", actions[0]["id"] == "yes_abc123", actions[0])
check("no 按钮 id 带前缀", actions[1]["id"] == "no_abc123", actions[1])
check("按钮都是回传请求", all(a["actionType"] == "request" for a in actions), actions)
check("按钮 id 不含命令正文",
      all("echo" not in json.dumps(a["id"]) for a in actions), actions)


class Msg:
    def __init__(self, content):
        self.content = content


print("== 回传解析：params 带值 ==")
pid, accept = C.parse_card_action(Msg({
    "cardPrivateData": {"params": {"pid": "abc123", "accept": "yes"}}
}))
check("yes 解析为 (pid, True)", pid == "abc123" and accept is True, (pid, accept))
pid, accept = C.parse_card_action(Msg({
    "cardPrivateData": {"params": {"pid": "abc123", "accept": "no"}}
}))
check("no 解析为 (pid, False)", pid == "abc123" and accept is False, (pid, accept))

print("== 回传解析：按钮 id 兜底 ==")
pid, accept = C.parse_card_action(Msg({
    "cardPrivateData": {"actionIds": ["yes_xyz"]}
}))
check("actionIds 还原 yes", pid == "xyz" and accept is True, (pid, accept))
pid, accept = C.parse_card_action(Msg({
    "cardPrivateData": {"actionIds": ["no_xyz"]}
}))
check("actionIds 还原 no", pid == "xyz" and accept is False, (pid, accept))

print("== 回传解析：content 为 JSON 字符串 ==")
pid, accept = C.parse_card_action(Msg(
    '{"cardPrivateData": {"params": {"pid": "s1", "accept": "yes"}}}'
))
check("字符串 content 可解析", pid == "s1" and accept is True, (pid, accept))

print("== 回传解析：异常输入 ==")
for name, val in [
    ("空 content", None),
    ("坏 JSON 字符串", "{bad"),
    ("无 cardPrivateData", {"foo": 1}),
    ("params 无 pid", {"cardPrivateData": {"params": {"accept": "yes"}}}),
    ("pid 非字符串", {"cardPrivateData": {"params": {"pid": 123, "accept": "yes"}}}),
    ("actionIds 为空", {"cardPrivateData": {"actionIds": []}}),
    ("按钮 id 无前缀", {"cardPrivateData": {"actionIds": ["btn_x"]}}),
]:
    got = C.parse_card_action(Msg(val))
    check(name + " 返回 (None, False)", got == (None, False), got)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
