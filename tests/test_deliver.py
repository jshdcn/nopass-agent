"""统一外发 deliver 的离线回归：HTTP 由 deliver 发、加签走 Connector 本地接口、企微 socket。"""
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "orchestrator.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

# ---- 桩掉未安装的渠道 SDK，便于导入 Connector 模块 ----
_ding = types.ModuleType("dingtalk_stream")
_ding.AckMessage = types.SimpleNamespace(STATUS_OK="OK")
_ding.ChatbotHandler = type("ChatbotHandler", (), {})
sys.modules["dingtalk_stream"] = _ding

_lark = types.ModuleType("lark_oapi")
_lark.Client = types.SimpleNamespace(builder=lambda: object())
_lark.ws = types.SimpleNamespace(Client=object)
_lark.LogLevel = types.SimpleNamespace(INFO="INFO")
sys.modules["lark_oapi"] = _lark

_im = types.ModuleType("lark_oapi.api.im.v1")
for _name in ("CreateMessageRequest", "CreateMessageRequestBody", "GetMessageRequest"):
    setattr(_im, _name, types.SimpleNamespace(builder=lambda: object()))
sys.modules["lark_oapi.api.im.v1"] = _im

_card_trigger = types.ModuleType(
    "lark_oapi.event.callback.model.p2_card_action_trigger"
)
_card_trigger.P2CardActionTriggerResponse = lambda *a, **k: {}
sys.modules["lark_oapi.event.callback.model.p2_card_action_trigger"] = _card_trigger

import requests

import deliver as D
import feishu_ws_server as FS
import dingtalk_stream_server as DT
import wechat_service_server as WX

_ENV_OLD = {}
for _k, _v in (
    ("FEISHU_APP_ID", "app-fs"), ("FEISHU_APP_SECRET", "secret-fs"),
    ("DINGTALK_CLIENT_ID", "app-dt"), ("DINGTALK_CLIENT_SECRET", "secret-dt"),
    ("DINGTALK_ROBOT_CODE", "robot-dt"),
    ("WECHAT_SERVICE_APP_ID", "app-wx"),
    ("WECHAT_SERVICE_APP_SECRET", "secret-wx"),
):
    _ENV_OLD[_k] = os.environ.get(_k)
    os.environ[_k] = _v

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


class FakeResp:
    def __init__(self, data, status=200, text=""):
        self._data = data
        self.status_code = status
        self.text = text

    def json(self):
        return self._data


print("== 分层边界：deliver 不直接 import Connector，只走本地加签接口 ==")
deliver_src = open(os.path.join(SRC, "deliver.py"), encoding="utf-8").read()
for forbidden in ("FEISHU_APP_SECRET", "DINGTALK_CLIENT_SECRET",
                  "WECHAT_SERVICE_APP_SECRET", "tenant_access_token",
                  "accessToken", "_TOKENS", "_SIGN_TOKENS", "importlib",
                  "feishu_ws_server", "dingtalk_stream_server",
                  "wechat_service_server"):
    check(f"deliver.py 不含 {forbidden}", forbidden not in deliver_src)
check("deliver.py 定义本地加签 socket 映射",
      "SIGN_SOCKETS" in deliver_src
      and "feishu-sign.sock" in deliver_src
      and "dingtalk-sign.sock" in deliver_src
      and "wechat-service-sign.sock" in deliver_src)
check("deliver.py 自己发飞书 HTTP",
      "requests.post" in deliver_src and "/im/v1/messages" in deliver_src)
check("deliver.py 自己发钉钉 HTTP",
      "/v1.0/robot/oToMessages/batchSend" in deliver_src)
check("deliver.py 自己发微信服务号 HTTP",
      "/message/custom/send" in deliver_src)
for mod, name in ((FS, "飞书"), (DT, "钉钉"), (WX, "微信服务号")):
    check(f"{name} Connector 模块内有 sign_request 方法",
          callable(getattr(mod, "sign_request", None)))
    check(f"{name} Connector 模块内有本地加签服务启动方法",
          callable(getattr(mod, "start_sign_server", None)))

print("== 参数校验 ==")
check("未知渠道拒绝", D.deliver("未知平台", "c1", "hi")[0] is False)
check("空 chat_id 拒绝", D.deliver("飞书", "", "hi") == (False, "缺少会话 ID"))
check("空文本拒绝", D.deliver("飞书", "c1", "") == (False, "内容为空"))

# 三个 Connector 的加签 socket 都临时拉起，避免碰线上路径
tmpdir = tempfile.mkdtemp()
paths = {
    "feishu": os.path.join(tmpdir, "feishu-sign.sock"),
    "dingtalk": os.path.join(tmpdir, "dingtalk-sign.sock"),
    "wechat-service": os.path.join(tmpdir, "wechat-service-sign.sock"),
}
servers = []
for mod, key in ((FS, "feishu"), (DT, "dingtalk"), (WX, "wechat-service")):
    servers.append(mod.start_sign_server(paths[key]))

old_sockets = dict(D.SIGN_SOCKETS)
old_post = requests.post
old_get = requests.get
D.SIGN_SOCKETS.clear()
D.SIGN_SOCKETS.update(paths)

http_log = []
token_seq = {"wx": 0}


def fake_post(url, **kwargs):
    http_log.append(("POST", url, kwargs))
    if "/auth/v3/tenant_access_token/internal" in url:
        return FakeResp({"tenant_access_token": "t-fs", "expire": 7200})
    if "/v1.0/oauth2/accessToken" in url:
        return FakeResp({"accessToken": "t-dt", "expireIn": 7200})
    if "/im/v1/messages" in url:
        return FakeResp({"code": 0})
    if "/oToMessages/batchSend" in url:
        return FakeResp({}, status=200, text="ok")
    if "/message/custom/send" in url:
        return FakeResp({"errcode": 0})
    raise AssertionError(f"意外 POST：{url}")


def fake_get(url, **kwargs):
    http_log.append(("GET", url, kwargs))
    if url.endswith("/cgi-bin/token"):
        token_seq["wx"] += 1
        return FakeResp({"access_token": f"t-wx-{token_seq['wx']}", "expires_in": 7200})
    raise AssertionError(f"意外 GET：{url}")


requests.post = fake_post
requests.get = fake_get
FS._SIGN_TOKENS.clear()
DT._SIGN_TOKENS.clear()
WX._token["value"] = ""
WX._token["expires_at"] = 0.0
token_seq["wx"] = 0

try:
    print("== 加签接口：socket 在 / 权限 / 返回结构 ==")
    for key, path in paths.items():
        check(f"{key} 加签 socket 已创建", os.path.exists(path))
        check(f"{key} 加签 socket 仅本账号可读写",
              stat.S_IMODE(os.stat(path).st_mode) == 0o600,
              oct(os.stat(path).st_mode))

    print("== 飞书：deliver 通过 socket 加签后自己发 HTTP ==")
    ok_fs, detail_fs = D.deliver("飞书", "oc_1", "你好")
    check("飞书发送成功", ok_fs is True, detail_fs)
    fs_msg = [x for x in http_log if "/im/v1/messages" in x[1]][0]
    check("飞书消息参数正确",
          fs_msg[2]["params"].get("receive_id_type") == "chat_id")
    check("飞书加签头来自 Connector 的 token",
          fs_msg[2]["headers"].get("Authorization") == "Bearer t-fs")
    check("飞书请求体由 deliver 拼装",
          fs_msg[2]["json"]["receive_id"] == "oc_1"
          and json.loads(fs_msg[2]["json"]["content"]) == {"text": "你好"})
    before = len([x for x in http_log if "tenant_access_token" in x[1]])
    check("飞书再次发送仍成功", D.deliver("lark", "oc_2", "again")[0] is True)
    after = len([x for x in http_log if "tenant_access_token" in x[1]])
    check("飞书 token 只由 Connector 进程取一次", before == after == 1,
          (before, after))

    print("== 钉钉：deliver 通过 socket 加签后自己发 HTTP ==")
    ok_dt, detail_dt = D.deliver("钉钉", "staff-1", "hi")
    check("钉钉发送成功", ok_dt is True, detail_dt)
    dt_msg = [x for x in http_log if "/oToMessages/batchSend" in x[1]][0]
    check("钉钉加签头来自 Connector",
          dt_msg[2]["headers"].get("x-acs-dingtalk-access-token") == "t-dt")
    check("钉钉 robotCode 字段由 Connector 加签接口返回",
          dt_msg[2]["json"]["robotCode"] == "robot-dt"
          and dt_msg[2]["json"]["userIds"] == ["staff-1"])
    before = len([x for x in http_log if "/oauth2/accessToken" in x[1]])
    check("钉钉再次发送仍成功", D.deliver("钉钉", "staff-2", "hi")[0] is True)
    after = len([x for x in http_log if "/oauth2/accessToken" in x[1]])
    check("钉钉 token 只由 Connector 进程取一次", before == after == 1,
          (before, after))
    check("钉钉群 ID 发送前拒绝", D.deliver("钉钉", "cid_group", "hi")[0] is False)

    print("== 微信服务号：deliver 通过 socket 加签后自己发客服消息 ==")
    ok_wx, detail_wx = D.deliver("微信服务号", "openid-1", "hello")
    check("微信服务号发送成功", ok_wx is True, detail_wx)
    wx_msg = [x for x in http_log if "/message/custom/send" in x[1]][0]
    check("微信 access_token 通过 URL 参数传入",
          wx_msg[2]["params"].get("access_token") == "t-wx-1")
    check("微信客服消息体由 deliver 拼装",
          json.loads(wx_msg[2]["data"].decode()) == {
              "touser": "openid-1", "msgtype": "text",
              "text": {"content": "hello"},
          })
    before = len([x for x in http_log if x[1].endswith("/cgi-bin/token")])
    check("微信服务号再次发送仍成功",
          D.deliver("wechat", "openid-1", "again")[0] is True)
    after = len([x for x in http_log if x[1].endswith("/cgi-bin/token")])
    check("微信 token 只由 Connector 进程取一次", before == after == 1,
          (before, after))

    print("== 微信服务号 token 失效时强制刷新并重试 ==")
    wx_calls = {"n": 0}


    def flaky_send_post(url, **kwargs):
        http_log.append(("POST", url, kwargs))
        if "/message/custom/send" in url:
            wx_calls["n"] += 1
            if wx_calls["n"] == 1:
                return FakeResp({"errcode": 40001, "errmsg": "invalid credential"})
            return FakeResp({"errcode": 0})
        return fake_post(url, **kwargs)


    requests.post = flaky_send_post
    token_before = len([x for x in http_log if x[1].endswith("/cgi-bin/token")])
    ok_retry, detail_retry = D.deliver("微信服务号", "openid-2", "retry")
    requests.post = fake_post
    token_after = len([x for x in http_log if x[1].endswith("/cgi-bin/token")])
    check("微信 token 失效后自动重试成功", ok_retry is True, detail_retry)
    check("微信 token 失效会触发 Connector 强制刷新一次",
          token_after == token_before + 1, (token_before, token_after))

    print("== 微信 Connector 自己的 send_text 也走 deliver ==")
    ok_wx_send = WX.send_text("openid-3", "via connector")
    check("微信 send_text 返回成功", ok_wx_send is True)
    last_wx = [x for x in http_log if "/message/custom/send" in x[1]][-1]
    check("微信 send_text 实际走 deliver 的客服消息请求",
          json.loads(last_wx[2]["data"].decode())["touser"] == "openid-3")

    print("== 加签接口异常 ==")
    old_fs_sign = FS.sign_request
    FS.sign_request = lambda force=False: (_ for _ in ()).throw(RuntimeError("sign boom"))
    try:
        ok_boom, detail_boom = D.deliver("飞书", "oc_1", "hi")
        check("加签异常经 socket 回传为发送失败",
              ok_boom is False and "sign boom" in detail_boom, detail_boom)
    finally:
        FS.sign_request = old_fs_sign

    D.SIGN_SOCKETS["feishu"] = os.path.join(tmpdir, "missing.sock")
    try:
        ok_missing, detail_missing = D.deliver("飞书", "oc_1", "hi")
        check("Connector 加签端点不存在时明确失败",
              ok_missing is False and "加签端点不存在" in detail_missing,
              detail_missing)
    finally:
        D.SIGN_SOCKETS["feishu"] = paths["feishu"]

finally:
    requests.post = old_post
    requests.get = old_get
    D.SIGN_SOCKETS.clear()
    D.SIGN_SOCKETS.update(old_sockets)
    for srv in servers:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
    for p in paths.values():
        try:
            os.unlink(p)
        except OSError:
            pass
    FS._SIGN_TOKENS.clear()
    DT._SIGN_TOKENS.clear()
    WX._token["value"] = ""
    WX._token["expires_at"] = 0.0

print("== 企微长连接仍由 Connector 自己发 ==")
sock_path = os.path.join(tmpdir, "wecom.sock")
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(1)
received = {}


def fake_wecom_server():
    conn, _ = srv.accept()
    try:
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        received["payload"] = json.loads(buf.decode() or "{}")
        conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
    finally:
        conn.close()


th = threading.Thread(target=fake_wecom_server, daemon=True)
th.start()
old_sock = D.WECOM_SOCK
D.WECOM_SOCK = sock_path
try:
    ok_wc, detail_wc = D.deliver("企业微信", "user-1", "hello wecom")
    th.join(timeout=5)
    check("企微 socket 投递成功", ok_wc is True, detail_wc)
    check("socket 只传 chat_id + text，不带 token/签名",
          received.get("payload") == {"chatid": "user-1", "text": "hello wecom"},
          received)
finally:
    srv.close()
    D.WECOM_SOCK = old_sock
    try:
        os.unlink(sock_path)
    except OSError:
        pass

D.WECOM_SOCK = os.path.join(tmpdir, "missing.sock")
try:
    check("企微 socket 不存在时返回失败",
          D.deliver("企微", "u1", "hi")[0] is False)
finally:
    D.WECOM_SOCK = old_sock

for _k, _old in _ENV_OLD.items():
    if _old is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _old

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)