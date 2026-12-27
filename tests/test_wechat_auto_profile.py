"""微信服务号自动建/删 profile 与回调加解密的离线回归。"""
import base64
import os
import stat
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

import config as C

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


tmp = tempfile.mkdtemp()
pdir = os.path.join(tmp, "profiles")
os.makedirs(pdir)
map_path = os.path.join(tmp, "profiles.map")
with open(map_path, "w", encoding="utf-8") as fh:
    fh.write("# channel bot_id uid profile\n"
             "feishu botF ou_hand hand\n"
             "wechat wxAPP openid_manual hand\n")
tmpl = os.path.join(tmp, "profile.template.env")
with open(tmpl, "w", encoding="utf-8") as fh:
    fh.write("AI_BASE_URL=https://t.example/v1\nAI_MODEL=t-model\n"
             "AI_API_KEY=t-key\nAGENT_ALLOW_SHELL=false\n")
with open(os.path.join(pdir, "hand.env"), "w", encoding="utf-8") as fh:
    fh.write("AI_MODEL=hand-model\n")

print("== 渠道级开关 ==")
os.environ["PROFILE_AUTO_CREATE"] = "wechat, 飞书"
check("渠道列表解析（含中文别名）",
      C.auto_profile_channels() == {"wechat", "feishu"}, C.auto_profile_channels())
os.environ["PROFILE_AUTO_CREATE"] = ""
check("未配置时默认关闭", C.auto_profile_channels() == set())

print("== 自动创建 ==")
os.environ["PROFILE_AUTO_CREATE"] = "wechat"
pid_a = C.ensure_profile("wechat", "wxAPP", "openid_A", map_path=map_path,
                         profiles_dir=pdir, template_path=tmpl)
check("自动创建返回 auto- 前缀的安全 id",
      pid_a.startswith("auto-") and len(pid_a) == len("auto-") + 16
      and pid_a.replace("-", "").isalnum(), pid_a)
check("同一三元组 id 稳定",
      pid_a == C.auto_profile_id("wechat", "wxAPP", "openid_A"))
env_a = os.path.join(pdir, f"{pid_a}.env")
check("profile 文件按模板原样复制",
      os.path.isfile(env_a)
      and open(env_a, encoding="utf-8").read() == open(tmpl, encoding="utf-8").read(), env_a)
check("profile 文件权限 600",
      stat.S_IMODE(os.stat(env_a).st_mode) == 0o600,
      oct(stat.S_IMODE(os.stat(env_a).st_mode)))
check("映射行已追加且可解析",
      C.resolve_profile("wechat", "wxAPP", "openid_A", map_path=map_path) == pid_a)
check("已有映射（手工指向 hand）不新建，直接复用",
      C.ensure_profile("wechat", "wxAPP", "openid_manual", map_path=map_path,
                       profiles_dir=pdir, template_path=tmpl) == "hand")
pid_b = C.ensure_profile("wechat", "wxAPP", "openid_B", map_path=map_path,
                         profiles_dir=pdir, template_path=tmpl)
check("不同用户各自一个 profile", pid_b and pid_b != pid_a, (pid_a, pid_b))
with open(map_path, encoding="utf-8") as fh:
    before = fh.read()
check("重复调用幂等：不重复追加映射行",
      C.ensure_profile("wechat", "wxAPP", "openid_A", map_path=map_path,
                       profiles_dir=pdir, template_path=tmpl) == pid_a
      and open(map_path, encoding="utf-8").read() == before)
check("未开自动创建的渠道不建",
      C.ensure_profile("dingtalk", "botD", "corp:u1", map_path=map_path,
                       profiles_dir=pdir, template_path=tmpl) == ""
      and C.resolve_profile("dingtalk", "botD", "corp:u1", map_path=map_path) == "")
os.environ["PROFILE_AUTO_CREATE"] = ""
check("全局关闭时也不建",
      C.ensure_profile("wechat", "wxAPP", "openid_C", map_path=map_path,
                       profiles_dir=pdir, template_path=tmpl) == "")
os.environ["PROFILE_AUTO_CREATE"] = "wechat"
check("模板缺失时不建、不写映射",
      C.ensure_profile("wechat", "wxAPP", "openid_D", map_path=map_path,
                       profiles_dir=pdir,
                       template_path=os.path.join(tmp, "no.template")) == ""
      and C.resolve_profile("wechat", "wxAPP", "openid_D", map_path=map_path) == "")

print("== 取关删除 ==")
removed = C.delete_profile("wechat", "wxAPP", "openid_A", map_path=map_path,
                           profiles_dir=pdir)
check("删除返回被移除的 profile", removed == [pid_a], removed)
check("映射行已删", C.resolve_profile("wechat", "wxAPP", "openid_A", map_path=map_path) == "")
check("自动创建的 profile 文件已删", not os.path.exists(env_a))
with open(map_path, encoding="utf-8") as fh:
    rest = fh.read()
check("其他用户的映射与注释原样保留",
      "# channel bot_id uid profile" in rest
      and "openid_manual hand" in rest and "openid_B" in rest
      and "openid_A" not in rest)
removed = C.delete_profile("wechat", "wxAPP", "openid_manual", map_path=map_path,
                           profiles_dir=pdir)
check("手工映射只删映射，不删共用 profile 文件",
      removed == ["hand"] and os.path.exists(os.path.join(pdir, "hand.env"))
      and C.resolve_profile("wechat", "wxAPP", "openid_manual", map_path=map_path) == "")
check("删不存在的映射返回空、不动文件",
      C.delete_profile("wechat", "wxAPP", "openid_nobody", map_path=map_path,
                       profiles_dir=pdir) == [])
check("取关删掉后可重新关注：同 id 重新建 profile",
      C.ensure_profile("wechat", "wxAPP", "openid_A", map_path=map_path,
                       profiles_dir=pdir, template_path=tmpl) == pid_a
      and os.path.isfile(env_a))

print("== 会话历史清理 ==")
sys.modules["config"].load_config = lambda: {}
import orchestrator as O

O._STORE = None
O._EXT = False
st = O.store()
key_a = f"{pid_a}:微信服务号:openid_A"
key_b = f"{pid_b}:微信服务号:openid_B"
st.append(key_a, "user", "A 的消息")
st.append(key_b, "user", "B 的消息")
O._PENDING["p1"] = ("/status", time.time(), "微信服务号", "openid_A", "openid_A", pid_a)
O._PENDING["p2"] = ("/status", time.time(), "微信服务号", "openid_B", "openid_B", pid_b)
check("清理返回成功", O.purge_session(pid_a, "微信服务号", "openid_A") is True)
check("被取关用户历史已清空", st.history(key_a) == [], st.history(key_a))
check("其他用户历史不受影响", len(st.history(key_b)) == 1, st.history(key_b))
check("待确认命令按 profile 一并清掉",
      "p1" not in O._PENDING and "p2" in O._PENDING, O._PENDING)


class NoClearStore:
    def append(self, *a, **kw):
        pass

    def history(self, *a, **kw):
        return []


O._STORE = NoClearStore()
check("外部存储未实现 clear 时返回 False",
      O.purge_session(pid_a, "微信服务号", "openid_A") is False)

print("== 回调加解密 ==")
from wxcrypto import WXBizMsgCrypt

aes_key = base64.b64encode(os.urandom(32)).decode()[:-1]
c = WXBizMsgCrypt("tok", aes_key, "wxAPP")
msg = ("<xml><MsgType><![CDATA[text]]></MsgType>"
       "<FromUserName><![CDATA[openid_A]]></FromUserName>"
       "<Content><![CDATA[你好]]></Content></xml>")
enc = c.encrypt(msg)
check("加密后能原样解回", c.decrypt(enc) == msg)
sig = c._sha1("tok", "1700000000", "nonce1", enc)
check("msg_signature 校验通过", c.verify_signature(sig, "1700000000", "nonce1", enc) is True)
check("签名不符被拒", c.verify_signature("bad", "1700000000", "nonce1", enc) is False)
url_sig = c._sha1("tok", "1700000000", "nonce1")
check("服务器配置验签返回 echostr",
      c.verify_url(url_sig, "1700000000", "nonce1", "echo-123") == "echo-123")
check("服务器配置验签失败返回 None",
      c.verify_url("bad", "1700000000", "nonce1", "echo-123") is None)

print("== 配置与打包 ==")
check("DEFAULTS 含自动创建开关与模板路径",
      "PROFILE_AUTO_CREATE" in C.DEFAULTS and "PROFILE_TEMPLATE_PATH" in C.DEFAULTS)
check("wechat 渠道别名", C._channel_key("微信服务号") == "wechat"
      and C._channel_key("wechat") == "wechat")
import importlib.util

spec = importlib.util.spec_from_file_location(
    "build_debs", os.path.join(os.path.dirname(HERE), "packaging", "build_debs.py"))
if spec is None or not os.path.isfile(spec.origin):
    spec = importlib.util.spec_from_file_location(
        "build_debs", "/opt/nopass-agent/build_debs.py")
bd = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(bd)
    names = [j["name"] for j in bd.JOBS]
    check("BASE_VER 为 0.3.0", bd.BASE_VER == "0.3.0", bd.BASE_VER)
    check("打包清单含 connector-wechat 及其 unit",
          "python3-nopass-agent-connector-wechat" in names
          and "nopass-agent-wechat.service" in
          [u for j in bd.JOBS for u in (j.get("units") or {})], names)
except Exception as exc:
    check("打包清单可加载", False, repr(exc))

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)