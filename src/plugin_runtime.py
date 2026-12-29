"""插件运行时编排：发现插件、挂载Skills、启动MCP并管理生命周期。

R6只把R1/R3/R4的平面能力接进一次进程运行期：
  - 启动时扫描插件目录，加载全部合法插件（单个组件/服务失败不影响其它项）
  - 有技能时构建SkillIndex，注册use_skill动态工具
  - 有MCP服务时启动MCPBridge，把MCP工具注册到同一个ToolRegistry
  - 系统管理员安装的插件视为可信，其暴露的工具直接进入当前进程可见工具集
Hooks执行由R5负责，本模块不执行hooks。
"""
import atexit
import os
import threading

from agent_plugins import (
    DEFAULT_PLUGIN_DATA_DIR,
    DEFAULT_PLUGIN_DIR,
    discover_plugins,
    plugin_type,
)
from agent_skills import SkillIndex, build_skill_index
from mcp_client import MCPBridge
from tool_registry import ToolRegistrationError, default_registry

_SKILL_TOOL_NAME = "use_skill"


class PluginRuntime:
    """一次进程内的插件运行态；加载后向编排层提供技能提示和动态工具。"""

    def __init__(self, plugin_dir=None, data_root=None, registry=None,
                 timeout=25):
        self.plugin_dir = plugin_dir or DEFAULT_PLUGIN_DIR
        self.data_root = data_root or DEFAULT_PLUGIN_DATA_DIR
        self.registry = registry or default_registry()
        self.timeout = timeout
        self.plugins = {}
        self.connectors = {}
        self.failures = []
        self.issues = []
        self.skill_index = SkillIndex()
        self.mcp_bridge = MCPBridge(registry=self.registry, timeout=timeout)
        self._skill_tool_registered = False
        self._loaded = False
        self._closed = False

    def load(self):
        if self._loaded:
            return self
        self._loaded = True
        try:
            plugins, failures = discover_plugins(
                self.plugin_dir, data_root=self.data_root)
        except Exception as exc:
            plugins, failures = {}, [(self.plugin_dir, f"插件目录无法扫描：{exc}")]
        self.failures.extend(failures)
        for plugin in sorted(plugins.values(), key=lambda item: item.name):
            self.issues.extend(f"{plugin.name}: {msg}" for msg in plugin.issues)
            self._ensure_data_dir(plugin)
            if plugin_type(plugin) == "connector":
                self.connectors[plugin.name] = plugin
            else:
                self.plugins[plugin.name] = plugin
        self.skill_index = build_skill_index(self.plugins)
        self.issues.extend(self.skill_index.issues)
        if self.skill_index.skills:
            try:
                self.skill_index.register_tool(
                    self.registry, tool_name=_SKILL_TOOL_NAME, source="skills",
                    allow_plugin=lambda plugin, ctx: self.plugin_enabled(
                        plugin, (ctx or {}).get("cfg")))
                self._skill_tool_registered = True
            except ToolRegistrationError as exc:
                self.issues.append(f"use_skill注册失败：{exc}")
        self.mcp_bridge.register_plugins(self.plugins)
        self.issues.extend(self.mcp_bridge.issues)
        return self

    def _ensure_data_dir(self, plugin):
        """为插件准备${PLUGIN_DATA}目录；失败只记issue，不阻断技能加载。"""
        try:
            base = os.path.realpath(self.data_root)
            target = os.path.join(base, plugin.name)
            if os.path.commonpath([base, os.path.realpath(target)]) != base:
                self.issues.append(f"{plugin.name}: PLUGIN_DATA路径逃出数据根目录")
                return
            os.makedirs(target, exist_ok=True)
            os.chmod(target, 0o700)
        except (OSError, ValueError) as exc:
            self.issues.append(
                f"{plugin.name}: PLUGIN_DATA目录不可用：{exc}")

    @staticmethod
    def parse_profile_plugins(raw):
        """解析profile的AGENT_PLUGINS；空表示不启用任何插件，*表示全部插件。"""
        return {
            part.strip().lower()
            for part in str(raw or "").replace(",", " ").split()
            if part.strip()
        }

    def plugin_enabled(self, plugin_name, cfg=None):
        """判断插件对当前profile是否启用；未配置或为空时默认不启用。"""
        names = self.parse_profile_plugins((cfg or {}).get("AGENT_PLUGINS"))
        if "*" in names:
            return True
        return str(plugin_name or "").lower() in names

    def _enabled_skill_plugins(self, cfg=None):
        return {name for name in self.plugins
                if self.plugin_enabled(name, cfg)}

    def skill_prompt(self, cfg=None):
        return self.skill_index.render_prompt(self._enabled_skill_plugins(cfg))

    def tool_names(self, cfg=None):
        names = []
        if self._skill_tool_registered:
            tool = self.registry.get(_SKILL_TOOL_NAME)
            if tool is not None and tool.source == "skills":
                if self.skill_index.skill_names(
                        self._enabled_skill_plugins(cfg)):
                    names.append(tool.name)
        for name, info in self.mcp_bridge.function_tools.items():
            if self.plugin_enabled(info.get("plugin", ""), cfg):
                if self.registry.get(name) is not None:
                    names.append(name)
        return names

    def tool_specs(self, cfg=None):
        specs = []
        for name in self.tool_names(cfg):
            tool = self.registry.get(name)
            if tool is not None:
                specs.append(tool.spec)
        return specs

    def has_tools(self, cfg=None):
        return bool(self.tool_names(cfg))

    def describe_status(self, cfg=None):
        lines = []
        if not self.plugins and not self.connectors and not self.failures:
            return ["- 插件: 无"]
        for path, error in self.failures:
            lines.append(
                f"- 插件加载失败: {os.path.basename(path)}：{error}")
        for name in sorted(self.plugins):
            plugin = self.plugins[name]
            version = plugin.manifest.get("version") or "未标版本"
            mcp_tools = sum(
                1 for info in self.mcp_bridge.function_tools.values()
                if info.get("plugin") == name)
            suffix = ""
            if cfg is not None and not self.plugin_enabled(name, cfg):
                suffix = "（当前profile未启用）"
            lines.append(
                f"- 插件 {name} {version}: 技能{len(plugin.skills)}，"
                f"MCP服务{len(plugin.mcp_servers)}，工具{mcp_tools}{suffix}")
        for name in sorted(self.connectors):
            plugin = self.connectors[name]
            version = plugin.manifest.get("version") or "未标版本"
            lines.append(
                f"- 连接器插件 {name} {version}: 仅宿主调用，不暴露给模型")
        if self.issues:
            lines.append(f"- 插件问题: {len(self.issues)}条")
        return lines

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._skill_tool_registered:
            tool = self.registry.get(_SKILL_TOOL_NAME)
            if tool is not None and tool.source == "skills":
                self.registry.unregister(_SKILL_TOOL_NAME)
            self._skill_tool_registered = False
        self.mcp_bridge.close()


_RUNTIME_LOCK = threading.RLock()
_RUNTIME = None
_ATEXIT_REGISTERED = False


def initialize_plugin_runtime(plugin_dir=None, data_root=None, registry=None,
                              timeout=25, replace=False):
    """初始化进程级插件运行态；默认只加载一次。"""
    global _RUNTIME, _ATEXIT_REGISTERED
    with _RUNTIME_LOCK:
        if _RUNTIME is not None and not replace:
            return _RUNTIME
        if _RUNTIME is not None and replace:
            _RUNTIME.close()
        runtime = PluginRuntime(
            plugin_dir=plugin_dir,
            data_root=data_root,
            registry=registry,
            timeout=timeout,
        ).load()
        _RUNTIME = runtime
        if not _ATEXIT_REGISTERED:
            atexit.register(close_plugin_runtime)
            _ATEXIT_REGISTERED = True
        return runtime


def ensure_plugin_runtime():
    return initialize_plugin_runtime()


def start_plugin_runtime():
    """服务启动时调用：加载插件并把加载/组件问题打到启动日志。"""
    runtime = ensure_plugin_runtime()
    for path, error in runtime.failures:
        print(f"[插件] 跳过 {path}：{error}", flush=True)
    for issue in runtime.issues:
        print(f"[插件] {issue}", flush=True)
    return runtime


def current_plugin_runtime():
    return _RUNTIME


def loaded_tool_specs(cfg=None):
    """只返回已初始化运行态中当前profile可见的插件工具，不触发插件扫描。"""
    runtime = _RUNTIME
    if runtime is None:
        return []
    return runtime.tool_specs(cfg)


def close_plugin_runtime():
    """关闭并清空进程级运行态；主要供测试与进程退出使用。"""
    global _RUNTIME
    with _RUNTIME_LOCK:
        runtime = _RUNTIME
        _RUNTIME = None
        if runtime is not None:
            runtime.close()
    return runtime