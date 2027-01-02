"""多机器人端点架构回归：端点单密钥、业务层取 bot_id、不维护传输绑定。"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "endpoints.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
    if not os.path.isdir(SRC):
        SRC = HERE
sys.path.insert(0, SRC)

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ---- 桩掉未安装的渠道 SDK ----
_ding = types.ModuleType("dingtalk_stream")
_ding.AckMessage = types.SimpleNamespace(STATUS_OK="OK")
_ding.ChatbotHandler = type("ChatbotHandler", (), {})
_ding.ChatbotMessage = types.SimpleNamespace(TOPIC="topic")
_ding.Credential = type("Credential", (), {"__init__": lambda self, *a, **k: None})
_ding.DingTalkStreamClient = type(
    "DingTalkStreamClient", (), {"__init__": lambda self, *a, **k: None})
sys.modules["dingtalk_stream"] = _ding

_aibot = types.ModuleType("aibot")
_aibot.WSClient = object
_aibot.WSClientOptions = object
_aibot.generate_req_id = lambda *_a, **_k: "req-stub"
sys.modules["aibot"] = _aibot

_lark = types.ModuleType("lark_oapi")
_lark.Client = types.SimpleNamespace(builder=lambda: object())
_lark.ws = types.SimpleNamespace(Client=object)
_lark.LogLevel = types.SimpleNamespace(INFO="INFO")
_lark.EventDispatcherHandler = types.SimpleNamespace(
    builder=lambda *a, **k: types.SimpleNamespace(
        register_p2_im_message_receive_v1=lambda *a, **k: None))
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

import endpoints as EP
import feishu_webhook as FW
import dingtalk_webhook as DW
import deliver as D
import wecom_webhook as WW
from wecom_webhook import WeComCrypto
import feishu_ws_server as FS
import dingtalk_stream_server as DT
import wecom_aibot_server as WC
import wechat_service_server as WS
from wxcrypto import WXBizMsgCrypt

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


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def b64key(seed):
    raw = (seed * 32).encode()[:32]
    return base64.b64encode(raw).decode().rstrip("=")


def encrypt_feishu(key_str, payload):
    key = hashlib.sha256(key_str.encode("utf-8")).digest()
    iv = os.urandom(16)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(padded) + enc.finalize()
    return base64.b64encode(iv + ciphertext).decode("ascii")


def feishu_args(payload, event_id, key, token):
    payload = json.loads(json.dumps(payload))
    payload["header"]["event_id"] = event_id
    payload["header"]["token"] = token
    enc = encrypt_feishu(key, payload)
    raw = json.dumps({"encrypt": enc}).encode()
    ts, nonce = "1798400100", "n-" + event_id
    sig = FW.compute_signature(ts, nonce, key, raw)
    return {
        "method": "POST", "path": "/lark", "query": {},
        "headers": {"x-lark-request-timestamp": ts,
                    "x-lark-request-nonce": nonce,
                    "x-lark-signature": sig},
        "body_b64": base64.b64encode(raw).decode(),
    }


def msg_payload(app_id, uid="ou_a", text="hi"):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "app_id": app_id},
        "event": {
            "sender": {"sender_id": {"open_id": uid}, "sender_type": "user"},
            "message": {
                "message_id": "om_" + uid + text, "chat_id": "oc_1",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "mentions": [], "parent_id": "", "root_id": "",
            },
        },
    }


tmp = tempfile.mkdtemp(prefix="nopass-bot-endpoint-")
env_path = os.path.join(tmp, "env")
write(env_path,
      "FEISHU_MODE=both\nFEISHU_APP_ID=app_ws\nFEISHU_APP_SECRET=sec_ws\n"
      "FEISHU_ENCRYPT_KEY=endpoint_key\nFEISHU_VERIFICATION_TOKEN=endpoint_tok\n")
endpoints_root = os.path.join(tmp, "endpoints")
# 端点域 apps 文件只放平台应用凭据；MODE / EncryptKey 不属于这里。
write(os.path.join(endpoints_root, "feishu", "apps", "a.env"),
      "FEISHU_APP_ID=cli_A\nFEISHU_APP_SECRET=sec_A\n"
      "FEISHU_MODE=webhook\nFEISHU_ENCRYPT_KEY=ignored_A\n")
write(os.path.join(endpoints_root, "feishu", "apps", "b.env"),
      "FEISHU_APP_ID=cli_B\nFEISHU_APP_SECRET=sec_B\n"
      "FEISHU_MODE=ws\nFEISHU_ENCRYPT_KEY=ignored_B\n")

print("== 端点域只存应用凭据 ==")
os.environ["NOPASS_ENV_PATH"] = env_path
os.environ["NOPASS_ENDPOINTS_DIR"] = endpoints_root
os.environ["FEISHU_MODE"] = "both"
os.environ["FEISHU_APP_ID"] = "app_ws"
os.environ["FEISHU_APP_SECRET"] = "sec_ws"
os.environ["FEISHU_ENCRYPT_KEY"] = "endpoint_key"
os.environ["FEISHU_VERIFICATION_TOKEN"] = "endpoint_tok"
fs_apps = EP.load_app_credentials("feishu")
check("按 apps 目录加载应用凭据", len(fs_apps) == 2
      and {b.get("FEISHU_APP_ID") for b in fs_apps} == {"cli_A", "cli_B"},
      fs_apps)
a_cfg, _err = EP.find_app_credentials("feishu", "cli_A")
check("apps 文件不接受 MODE / EncryptKey",
      a_cfg and "FEISHU_MODE" not in a_cfg
      and "FEISHU_ENCRYPT_KEY" not in a_cfg, a_cfg)
legacy = EP.load_app_credentials(
    "feishu", env_path=env_path, endpoints_dir=os.path.join(tmp, "empty"))
check("无 apps 目录时退回旧单 bot env",
      len(legacy) == 1 and legacy[0].get("_legacy")
      and legacy[0].get("FEISHU_APP_ID") == "app_ws")

print("== 飞书端点单密钥 + 报文取 app_id ==")
resp_a = FW.verify_inbound(feishu_args(
    msg_payload("cli_A", "ou_a", "hi"), "evA", "endpoint_key", "endpoint_tok"))
resp_unknown = FW.verify_inbound(feishu_args(
    msg_payload("cli_NEW", "ou_x", "hi"), "evN",
    "endpoint_key", "endpoint_tok"))
check("端点只用一把 key 验签解密，bot_id 取报文 app_id",
      resp_a["status"] == 200 and resp_a["events"][0]["bot_id"] == "cli_A"
      and resp_unknown["status"] == 200
      and resp_unknown["events"][0]["bot_id"] == "cli_NEW",
      (resp_a, resp_unknown))
resp_bad = FW.verify_inbound(feishu_args(
    msg_payload("cli_A"), "evBad", "wrong_key", "endpoint_tok"))
check("用错端点 key 的飞书报文被拒", resp_bad["status"] == 403, resp_bad)
no_app = msg_payload("", "ou_a", "hi")
resp_noapp = FW.verify_inbound(feishu_args(
    no_app, "evNoApp", "endpoint_key", "endpoint_tok"))
check("报文缺 app_id 拒绝，不拿配置兜底",
      resp_noapp["status"] == 403, resp_noapp)
url_payload = {"type": "url_verification", "challenge": "ch-1",
               "token": "endpoint_tok"}
resp_url = FW.verify_inbound({
    "method": "POST", "path": "/lark", "query": {}, "headers": {},
    "body_b64": base64.b64encode(json.dumps({
        "encrypt": encrypt_feishu("endpoint_key", url_payload)}).encode()).decode(),
})
check("URL 验证用端点 key 解密并回 challenge",
      resp_url["status"] == 200
      and json.loads(resp_url["body"]) == {"challenge": "ch-1"}, resp_url)

print("== 企业微信端点单密钥 ==")
wc_key = b64key("a")
os.environ["WECOM_BOT_TOKEN"] = "tok_endpoint"
os.environ["WECOM_BOT_ENCODING_AES_KEY"] = wc_key
crypt = WeComCrypto("tok_endpoint", wc_key)
wc_payload = {
    "msgtype": "text", "text": {"content": "企微"},
    "from": {"userid": "u1"}, "msgid": "wc-m1",
    "aibotid": "wc_B", "response_url": "https://example.invalid/r",
}
enc = crypt.encrypt(json.dumps(wc_payload, ensure_ascii=False))
ts, nonce = "1700000000", "n"
sig = crypt.signature(ts, nonce, enc)
resp_wc = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": [sig], "timestamp": [ts], "nonce": [nonce]},
    "headers": {}, "body_b64": base64.b64encode(
        json.dumps({"encrypt": enc}).encode()).decode(),
})
check("企微单聊不伪造 chatid，bot_id 取 aibotid",
      resp_wc["status"] == 200 and resp_wc["events"][0]["bot_id"] == "wc_B"
      and resp_wc["events"][0]["sender"] == "u1"
      and resp_wc["events"][0]["chat_id"] == "", resp_wc)
resp_wc_bad = WW.verify_inbound({
    "method": "POST", "path": "/wecom",
    "query": {"msg_signature": ["bad"], "timestamp": [ts], "nonce": [nonce]},
    "headers": {}, "body_b64": base64.b64encode(
        json.dumps({"encrypt": enc}).encode()).decode(),
})
check("企微错误签名被拒", resp_wc_bad["status"] == 403, resp_wc_bad)

print("== 钉钉端点单密钥 ==")
os.environ["DINGTALK_SIGN_SECRET"] = "ding_endpoint_sec"
dt_payload = {
    "msgtype": "text", "text": {"content": "你好"},
    "senderCorpId": "corp1", "senderStaffId": "staff1",
    "conversationType": "1", "conversationId": "cid", "msgId": "m1",
    "robotCode": "din_B",
}
ts = str(int(time.time() * 1000))
sig = DW.sign(ts, "ding_endpoint_sec")
resp_dt = DW.verify_inbound({
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": sig},
    "body_b64": base64.b64encode(
        json.dumps(dt_payload, ensure_ascii=False).encode()).decode(),
})
check("钉钉端点验签后从 robotCode 取 bot_id",
      resp_dt["status"] == 200 and resp_dt["events"][0]["bot_id"] == "din_B",
      resp_dt)
resp_dt_bad = DW.verify_inbound({
    "method": "POST", "path": "/dingtalk", "query": {},
    "headers": {"timestamp": ts, "sign": DW.sign(ts, "wrong")},
    "body_b64": base64.b64encode(
        json.dumps(dt_payload, ensure_ascii=False).encode()).decode(),
})
check("钉钉错误端点签名被拒", resp_dt_bad["status"] == 403, resp_dt_bad)

resp_dt_probe = DW.verify_inbound({
    "method": "GET", "path": "/dingtalk", "query": {}, "headers": {},
    "body_b64": "",
})
check("钉钉 GET 探活返回 200 且不产生事件",
      resp_dt_probe["status"] == 200 and resp_dt_probe["events"] == [],
      resp_dt_probe)
resp_dt_put = DW.verify_inbound({
    "method": "PUT", "path": "/dingtalk", "query": {}, "headers": {},
    "body_b64": "",
})
check("钉钉非 GET/POST 方法仍返回 405", resp_dt_put["status"] == 405, resp_dt_put)

print("== 微信服务号端点 key 与 receive_id 取 app_id ==")
wx_key = b64key("c")
os.environ["WECHAT_SERVICE_TOKEN"] = "wx_tok"
os.environ["WECHAT_SERVICE_ENCODING_AES_KEY"] = wx_key
xml_plain = ("<xml><MsgType><![CDATA[text]]></MsgType>"
             "<FromUserName><![CDATA[open1]]></FromUserName>"
             "<Content><![CDATA[hi]]></Content></xml>")
sender_crypt = WXBizMsgCrypt("wx_tok", wx_key, "wx_App_2")
encrypted_xml = sender_crypt.encrypt(xml_plain)
endpoint_crypt = WS._load_endpoint_crypt()
decrypted_xml, app_id = endpoint_crypt.decrypt_with_appid(encrypted_xml)
check("端点用一把 key 解密并取 receive_id 作为 app_id",
      app_id == "wx_App_2" and "hi" in decrypted_xml, (app_id, decrypted_xml))

print("== 实例级模式 ==")
mode, ws_id = FS._load_runtime()
check("飞书模式只看 FEISHU_MODE，不看 bot 文件",
      mode == "both" and ws_id == "app_ws", (mode, ws_id))
os.environ["WECOM_MODE"] = "both"
os.environ["WECHAT_BOT_ID"] = "wc_ws"
os.environ["WECHAT_BOT_SECRET"] = "wc_secret"
wc_mode, wc_ws_id = WC._load_runtime()
check("企微模式只看 WECOM_MODE", wc_mode == "both" and wc_ws_id == "wc_ws",
      (wc_mode, wc_ws_id))
os.environ["DINGTALK_MODE"] = "stream"
os.environ["DINGTALK_CLIENT_ID"] = "din_ws"
os.environ["DINGTALK_CLIENT_SECRET"] = "din_secret"
dt_mode, dt_ws_id = DT._load_runtime()
check("钉钉模式只看 DINGTALK_MODE", dt_mode == "stream" and dt_ws_id == "din_ws",
      (dt_mode, dt_ws_id))

print("== 企微 HTTP 回复只用本条 response_url ==")
posted = []
orig_post = WC.requests.post
orig_resolve = WC.resolve_profile_config
orig_respond = WC.respond
orig_deliver = WC.deliver


class _FakeResp:
    status_code = 200

    def __init__(self, url):
        self.url = url

    def json(self):
        return {"errcode": 0}


def _fake_post(url, **kwargs):
    posted.append((url, kwargs.get("json")))
    return _FakeResp(url)


two_entered = threading.Event()
seen_ctx = {}


def _fake_respond(text, ctx):
    seen_ctx[text] = dict(ctx)
    if text == "one":
        two_entered.wait(2)
        return [{"type": "text", "text": "reply-one"}]
    if text == "two":
        two_entered.set()
        return [{"type": "text", "text": "reply-two"}]
    return [{"type": "text", "text": "x"}]


WC.requests.post = _fake_post
WC.resolve_profile_config = lambda *a: ("p1", {})
WC.respond = _fake_respond
WC.deliver = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("不应回退长连接"))
try:
    t1 = threading.Thread(target=WC._process_http_event, args=({
        "kind": "message", "sender": "u1", "chat_id": "",
        "text": "one", "dedup_key": "msg-one",
        "response_url": "https://example.invalid/url-one",
        "bot_id": "wc_A",
    },))
    t1.start()
    time.sleep(0.05)
    t2 = threading.Thread(target=WC._process_http_event, args=({
        "kind": "message", "sender": "u1", "chat_id": "",
        "text": "two", "dedup_key": "msg-two",
        "response_url": "https://example.invalid/url-two",
        "bot_id": "wc_A",
    },))
    t2.start()
    t1.join(3)
    t2.join(3)
    by_url = {u: body for u, body in posted}
    check("两条消息各自用本条 response_url，不互相覆盖",
          by_url.get("https://example.invalid/url-one", {}).get(
              "markdown", {}).get("content") == "reply-one"
          and by_url.get("https://example.invalid/url-two", {}).get(
              "markdown", {}).get("content") == "reply-two",
          posted)
    check("单聊没有 chatid 时保持为空，不拿 sender 冒充",
          seen_ctx.get("one", {}).get("chat_id") == ""
          and seen_ctx.get("one", {}).get("sender") == "u1",
          seen_ctx.get("one"))

    posted.clear()

    def _fail_post(url, **kwargs):
        posted.append((url, kwargs.get("json")))
        return types.SimpleNamespace(
            status_code=200, json=lambda: {"errcode": 60140})

    WC.requests.post = _fail_post
    called = []
    WC.deliver = lambda *a, **k: called.append(a) or (True, "")
    WC.respond = lambda text, ctx: [{"type": "text", "text": "reply-fail"}]
    archived = []
    orig_record = WC.orchestrator._record_undelivered
    WC.orchestrator._record_undelivered = lambda ctx, text: archived.append(
        (ctx.get("sender"), text))
    try:
        WC._process_http_event({
            "kind": "message", "sender": "u1", "chat_id": "",
            "text": "fail", "dedup_key": "msg-fail",
            "response_url": "https://example.invalid/url-fail",
            "bot_id": "wc_A",
        })
    finally:
        WC.orchestrator._record_undelivered = orig_record
    check("HTTP 回复失败只记录并写未送达存档，不跨模式回退长连接",
          len(posted) == 1 and not called
          and archived == [("u1", "reply-fail")],
          (posted, called, archived))
finally:
    WC.requests.post = orig_post
    WC.resolve_profile_config = orig_resolve
    WC.respond = orig_respond
    WC.deliver = orig_deliver

print("== 出站按 bot_id 取凭据 ==")
TOKENS = {}


class _HttpResp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data
        self.text = json.dumps(data)

    def json(self):
        return self._data


def _fake_http_post(url, **kwargs):
    if "tenant_access_token" in url:
        app_id = kwargs.get("json", {}).get("app_id")
        TOKENS["token_req_" + app_id] = TOKENS.get("token_req_" + app_id, 0) + 1
        return _HttpResp(200, {"tenant_access_token": "tok_" + app_id,
                               "expire": 7200})
    auth = (kwargs.get("headers") or {}).get("Authorization", "")
    TOKENS.setdefault("sends", []).append(auth)
    return _HttpResp(200, {"code": 0})


orig_post = D.requests.post
orig_tokens = dict(D._TOKENS)
D.requests.post = _fake_http_post
D._TOKENS.clear()
try:
    ok_a, detail_a = D.deliver("feishu", "oc_1", "hi", bot_id="cli_A")
    ok_b, detail_b = D.deliver("feishu", "oc_2", "hi", bot_id="cli_B")
    ok_a2, detail_a2 = D.deliver("feishu", "oc_1", "hi2", bot_id="cli_A")
    missing, missing_detail = D.deliver("feishu", "oc_1", "hi")
    unknown, unknown_detail = D.deliver("feishu", "oc_1", "hi", bot_id="nope")
finally:
    D.requests.post = orig_post
    D._TOKENS.clear()
    D._TOKENS.update(orig_tokens)
check("两个 bot 分别用自己的 app 换 token 并发消息",
      ok_a and ok_b and ok_a2
      and TOKENS.get("token_req_cli_A") == 1
      and TOKENS.get("token_req_cli_B") == 1
      and TOKENS.get("sends") == ["Bearer tok_cli_A", "Bearer tok_cli_B",
                                  "Bearer tok_cli_A"],
      (ok_a, detail_a, ok_b, detail_b, TOKENS))
check("多 bot 省略 bot_id 或未知 bot_id 明确拒绝",
      not missing and "bot_id" in missing_detail
      and not unknown and "未找到" in unknown_detail,
      (missing_detail, unknown_detail))

print("== 飞书 webhook 未知 bot 不按清单拒绝 ==")
seen_events = []
orig_on_message = FS.on_message
try:
    FS.on_message = lambda data, bid=None: seen_events.append(bid)
    FS._process_http_event({
        "kind": "message", "payload": msg_payload("cli_UNKNOWN"),
        "bot_id": "cli_UNKNOWN",
    })
finally:
    FS.on_message = orig_on_message
check("未知 bot_id 原样交给业务层",
      seen_events == ["cli_UNKNOWN"], seen_events)

print("== 未声明 MODE 不预设传输方式 ==")


def _raises_runtime_error(fn):
    try:
        fn()
    except RuntimeError:
        return True
    return False


for _label, _mod, _key in (("飞书", FS, "FEISHU_MODE"),
                           ("企微", WC, "WECOM_MODE"),
                           ("钉钉", DT, "DINGTALK_MODE")):
    _saved_mode = os.environ.pop(_key, None)
    try:
        check(f"{_label}未声明 MODE 拒绝启动",
              _raises_runtime_error(_mod._load_runtime), _key)
        os.environ[_key] = "wbesocket"
        check(f"{_label}取值无法识别也拒绝启动",
              _raises_runtime_error(_mod._load_runtime), _key)
    finally:
        os.environ.pop(_key, None)
        if _saved_mode is not None:
            os.environ[_key] = _saved_mode

print()
print("== 钉钉入站留有可查观测 ==")


def _capture(fn):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


_http_ev = _capture(lambda: DT._process_http_event_impl(
    {"bot_id": "b1", "dedup_key": "m1"}))
check("HTTP 入站打印 dingtalk_http_inbound", "dingtalk_http_inbound" in _http_ev)
check("HTTP 缺字段打印 dropped 与 reason",
      "dingtalk_http_dropped" in _http_ev and "missing_field" in _http_ev)


class _FakeMsg:
    def __init__(self, d):
        self.message_id = d.get("msgId", "")
        self.text = None
        self.sender_corp_id = ""
        self.sender_staff_id = ""
        self.conversation_id = ""
        self.sender_id = ""


class _FakeCb:
    def __init__(self, d):
        self.data = d


_DT_ORIG_MSG = DT.dingtalk_stream.ChatbotMessage
DT.dingtalk_stream.ChatbotMessage = types.SimpleNamespace(
    TOPIC="topic", from_dict=lambda d: _FakeMsg(d))
try:
    import asyncio
    _stream_ev = _capture(
        lambda: asyncio.run(DT.BotHandler()._process(
            _FakeCb({"robotCode": "b1", "msgId": "m2"}))))
finally:
    DT.dingtalk_stream.ChatbotMessage = _DT_ORIG_MSG
check("Stream 入站打印 dingtalk_stream_inbound",
      "dingtalk_stream_inbound" in _stream_ev)
check("Stream 非文本打印 dropped 与 reason",
      "dingtalk_stream_dropped" in _stream_ev and "non_text" in _stream_ev)

print()
print(f"通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    print("失败项：" + "、".join(bad))
sys.exit(1 if bad else 0)
