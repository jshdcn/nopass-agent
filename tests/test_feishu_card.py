"""飞书确认卡片构造与回传解析回归（连接器插件协议层）。"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "connectors", "feishu")
sys.path.insert(0, SRC)
import protocol as C  # noqa: E402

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

print("== 回传解析 ==")


def payload(value):
    return {
        "event": {
            "operator": {"open_id": "ou_1"},
            "action": {"value": value},
            "context": {"open_chat_id": "oc_1"},
        }
    }


got = C.card_action(payload({"pid": "abc123", "accept": "yes"}))
check("yes 解析", got and got["pid"] == "abc123" and got["accept"] is True, got)
got = C.card_action(payload({"pid": "abc123", "accept": "no"}))
check("no 解析", got and got["pid"] == "abc123" and got["accept"] is False, got)
got = C.card_action(payload('{"pid": "xyz", "accept": "yes"}'))
check("字符串 value 可解析", got and got["pid"] == "xyz" and got["accept"] is True, got)

for name, val in [
    ("空 value", None),
    ("无 pid", {"accept": "yes"}),
    ("pid 非字符串", {"pid": 123, "accept": "yes"}),
    ("坏 JSON 字符串", "{bad"),
]:
    got = C.card_action(payload(val))
    check(name + " 返回 None", got is None, got)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)