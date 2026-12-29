"""宿主直接调用的连接器插件运行时。

连接器插件不是模型工具：它们按 Agent Plugins 打包，在 plugin.json 的
extensions["cn.nopass.plugin"].type 标记为 "connector"，只暴露
verify_inbound / send 两个 MCP 工具。宿主作为 MCP Client 直接调用，
按需临时拉起 stdio 子进程，调用完即关闭，不留下常驻连接器进程。
"""
import json
import os
import threading

from agent_plugins import (
    DEFAULT_PLUGIN_DATA_DIR,
    DEFAULT_PLUGIN_DIR,
    discover_plugins,
    expanded_mcp_server,
    plugin_type,
)
from mcp_client import MCPClient

NOPASS_EXTENSION = "cn.nopass.plugin"
PLUGIN_CONFIG_DIR = os.environ.get(
    "NOPASS_PLUGIN_CONFIG_DIR", "/etc/nopass-agent/plugins")
CORE_DIR = os.path.dirname(os.path.abspath(__file__))

CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu", "lark": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom", "企微": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}


class ConnectorError(Exception):
    """连接器插件不可用、返回非法结果或调用失败。"""


def plugin_config_env(name, config_dir=None):
    """读取 /etc/nopass-agent/plugins/<name>/env；文件不存在返回空字典。"""
    base = config_dir or os.environ.get(
        "NOPASS_PLUGIN_CONFIG_DIR", PLUGIN_CONFIG_DIR)
    path = os.path.join(base, name, "env")
    try:
        from dotenv import dotenv_values
        values = dotenv_values(path)
    except Exception:
        values = {}
    return {str(k): str(v) for k, v in values.items() if v is not None}


def _require_connector(plugin):
    if plugin_type(plugin) != "connector":
        raise ConnectorError(f"插件 {getattr(plugin, 'name', '')} 不是连接器插件")
    if len(plugin.mcp_servers) != 1:
        raise ConnectorError(
            f"连接器插件 {plugin.name} 必须且只能声明一个 MCP Server")
    server_name, server_cfg = next(iter(plugin.mcp_servers.items()))
    if server_cfg.get("type") != "stdio":
        raise ConnectorError(
            f"连接器插件 {plugin.name} 只能使用 stdio MCP Server")
    return server_name, server_cfg


class ConnectorManager:
    """连接器插件发现与按次调用。"""

    def __init__(self, plugins=None, plugin_dir=None, data_root=None,
                 config_dir=None, timeout=20):
        self.plugin_dir = plugin_dir or DEFAULT_PLUGIN_DIR
        self.data_root = data_root or DEFAULT_PLUGIN_DATA_DIR
        self.config_dir = config_dir
        self.timeout = timeout
        if plugins is None:
            discovered, _failures = discover_plugins(
                self.plugin_dir, data_root=self.data_root)
            plugins = discovered
        self.plugins = {
            name: plugin for name, plugin in plugins.items()
            if plugin_type(plugin) == "connector"
        }
        self.issues = []

    def names(self):
        return sorted(self.plugins)

    def _build_config(self, plugin, server_cfg):
        expanded = expanded_mcp_server(server_cfg, plugin.root, plugin.data_dir)
        env = dict(expanded.get("env") or {})
        env.update(plugin_config_env(plugin.name, self.config_dir))
        env["NOPASS_CORE_DIR"] = CORE_DIR
        expanded["env"] = env
        expanded["plugin_root"] = plugin.root
        expanded["plugin_data"] = plugin.data_dir
        return expanded

    def call(self, connector_name, tool_name, arguments=None, timeout=None):
        plugin = self.plugins.get(connector_name)
        if plugin is None:
            raise ConnectorError(f"连接器插件未安装：{connector_name}")
        _server_name, server_cfg = _require_connector(plugin)
        os.makedirs(plugin.data_dir, exist_ok=True)
        client = None
        try:
            client = MCPClient(
                self._build_config(plugin, server_cfg),
                server_name=f"{plugin.name}.connector",
                timeout=self.timeout if timeout is None else timeout,
            )
            client.connect()
            result = client.call_tool_raw(
                tool_name, arguments if arguments is not None else {},
                timeout=self.timeout if timeout is None else timeout)
            return result
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorError(f"{connector_name}/{tool_name} 调用失败：{exc}") from exc
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def verify_inbound(self, connector_name, request, timeout=5):
        result = self.call(connector_name, "verify_inbound", request, timeout=timeout)
        if not isinstance(result, dict):
            raise ConnectorError(f"{connector_name}/verify_inbound 返回非对象")
        status = result.get("status", 200)
        if not isinstance(status, int):
            raise ConnectorError(f"{connector_name}/verify_inbound 返回非法status")
        events = result.get("events") or []
        if not isinstance(events, list):
            raise ConnectorError(f"{connector_name}/verify_inbound 返回非法events")
        return {
            "status": status,
            "headers": result.get("headers") if isinstance(result.get("headers"), dict) else {},
            "body": result.get("body") if isinstance(result.get("body"), str) else "",
            "body_b64": result.get("body_b64") if isinstance(result.get("body_b64"), str) else "",
            "events": events,
        }

    def send(self, connector_name, payload, timeout=20):
        result = self.call(connector_name, "send", payload, timeout=timeout)
        if not isinstance(result, dict):
            raise ConnectorError(f"{connector_name}/send 返回非对象")
        return {
            "ok": bool(result.get("ok")),
            "detail": str(result.get("detail") or ""),
        }

    @staticmethod
    def channel_key(channel):
        raw = str(channel or "").strip()
        return CHANNEL_ALIASES.get(raw) or CHANNEL_ALIASES.get(raw.lower()) or ""

    def _deliver_channel(self, channel, chat_id, payload):
        key = self.channel_key(channel)
        if not key:
            return False, f"未知渠道：{channel}"
        if not chat_id:
            return False, "缺少会话 ID"
        try:
            result = self.send(key, payload)
        except Exception as exc:
            return False, f"{key} 推送异常：{exc}"
        if result.get("ok"):
            return True, ""
        return False, result.get("detail") or f"{key} 发送失败"

    def deliver(self, channel, chat_id, text):
        """往指定渠道的指定会话推一条文本。返回 (ok, 错误详情)。"""
        if not text:
            return False, "内容为空"
        return self._deliver_channel(channel, chat_id, {
            "kind": "text",
            "chat_id": str(chat_id),
            "text": str(text),
        })

    def deliver_action(self, channel, chat_id, action, sender=""):
        """发送编排层动作（text / confirm 等）；由连接器插件负责渲染。"""
        if not isinstance(action, dict):
            return False, "动作必须是对象"
        return self._deliver_channel(channel, chat_id, {
            "kind": "action",
            "chat_id": str(chat_id),
            "sender": str(sender or ""),
            "action": action,
        })


_LOCK = threading.RLock()
_MANAGER = None


def set_connector_manager(manager):
    global _MANAGER
    with _LOCK:
        _MANAGER = manager


def get_connector_manager():
    global _MANAGER
    with _LOCK:
        if _MANAGER is None:
            _MANAGER = ConnectorManager()
        return _MANAGER


def reset_connector_manager():
    global _MANAGER
    with _LOCK:
        _MANAGER = None
