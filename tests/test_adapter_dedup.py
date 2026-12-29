"""宿主入站去重回归：公共 dedup 模块与 im_host 按连接器分表。"""
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import dedup  # noqa: E402
import im_host  # noqa: E402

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


print("== 公共去重表 ==")
seen = dedup.make_seen()
check("首次放行", seen.first_seen("msg-a") is True)
check("重复被拦", seen.first_seen("msg-a") is False)
check("不同标识放行", seen.first_seen("msg-b") is True)
check("空标识放行", seen.first_seen("") is True)
seen_ttl = dedup.make_seen(ttl=0)
check("ttl=0 首次登记", seen_ttl.first_seen("ttl-1") is True)
check("ttl=0 过期后放行", seen_ttl.first_seen("ttl-1") is True)
seen_locked = dedup.make_seen(lock=threading.Lock())
check("带锁重复拦截", seen_locked.first_seen("x") is True
      and seen_locked.first_seen("x") is False)

print("== 宿主按连接器隔离去重 ==")
im_host._seen.clear()
check("飞书首次消息放行",
      im_host._dedup("feishu", {"dedup_key": "same"}) is True)
check("飞书重复消息被拦",
      im_host._dedup("feishu", {"dedup_key": "same"}) is False)
check("企微相同 dedup_key 不受飞书影响",
      im_host._dedup("wecom", {"dedup_key": "same"}) is True)
check("无 dedup_key 不拦截", im_host._dedup("feishu", {}) is True)

print("== 路由解析 ==")
routes = im_host.parse_routes()
check("默认四路入站",
      routes.get("/lark") == "feishu"
      and routes.get("/dingtalk") == "dingtalk"
      and routes.get("/wecom") == "wecom"
      and routes.get("/wechat") == "wechat-service", routes)
custom = im_host.parse_routes("feishu=/lark,wechat-service:/wx")
check("显式配置可覆盖",
      custom.get("/lark") == "feishu"
      and custom.get("/wx") == "wechat-service", custom)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)