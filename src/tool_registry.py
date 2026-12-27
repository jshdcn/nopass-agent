"""动态工具注册表：内置工具、插件工具统一的声明与执行入口。

R2只负责“注册、按profile过滤、查找、调用、失败隔离”，不解析插件包，
也不启动MCP或执行hooks。工具spec保持OpenAI Function calling结构：
  {"type": "function", "function": {"name", "description", "parameters"}}
"""
import copy
import re
import threading
from dataclasses import dataclass, field

_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# 原生 Function calling 工具表。probe 不设命令白名单：
# 能力边界由账号权限（动态用户、只读文件系统）与网络权限（独立 netns）兜底。
BUILTIN_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "probe",
            "description": (
                "在隔离身份下执行一条服务器观察命令。命令不设白名单，但单元为临时动态账号，"
                "不落盘、无网络能力、跑完即销。可读 /proc 的进程与内存、挂载与磁盘、可读文件内容；"
                "无网络、无 systemd 状态、无 journal。结果只回喂模型，不直接推给聊天用户。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的单条命令"}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose",
            "description": (
                "提议一项以服务器身份执行的运维动作，需聊天用户在确认卡片上点接受后才会执行。"
                "支持两类：一条 shell 命令（写入、改配置、装包等高权限操作，观察类需求改用 probe），"
                "或 /sethome、/update、/status 三个运维动作；/update 耗时较长且会重启三个连接器服务。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "建议执行的 shell 命令或运维动作"}
                },
                "required": ["command"],
            },
        },
    },
]


class ToolRegistrationError(ValueError):
    """工具声明非法或与已注册工具冲突。"""


@dataclass(frozen=True)
class Tool:
    name: str
    spec: dict
    handler: object = None
    source: str = "builtin"


@dataclass
class ToolRegistry:
    _tools: dict = field(default_factory=dict)
    _lock: object = field(default_factory=threading.RLock)

    @staticmethod
    def parse_names(raw):
        """把AGENT_TOOLS字符串解析成小写名称集合。"""
        return {
            part.strip().lower()
            for part in str(raw or "").replace(",", " ").split()
            if part.strip()
        }

    def register(self, spec, handler=None, source="builtin", replace=False):
        """注册一个工具；同名冲突默认抛错，replace=True才替换。"""
        if not isinstance(spec, dict) or spec.get("type") != "function":
            raise ToolRegistrationError("工具spec必须是type=function对象")
        function = spec.get("function")
        if not isinstance(function, dict):
            raise ToolRegistrationError("工具spec缺少function对象")
        name = function.get("name")
        if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
            raise ToolRegistrationError(f"工具名非法：{name!r}")
        if not isinstance(function.get("description", ""), str):
            raise ToolRegistrationError(f"工具{name}的description必须是字符串")
        params = function.get("parameters")
        if not isinstance(params, dict):
            raise ToolRegistrationError(f"工具{name}缺少parameters对象")
        if handler is not None and not callable(handler):
            raise ToolRegistrationError(f"工具{name}的handler不可调用")
        with self._lock:
            if name in self._tools and not replace:
                raise ToolRegistrationError(f"工具名重复：{name}")
            tool = Tool(
                name=name,
                spec=copy.deepcopy(spec),
                handler=handler,
                source=str(source or ""),
            )
            self._tools[name] = tool
            return tool

    def register_many(self, specs, source="plugin"):
        """批量注册；单个工具失败不影响其它工具，返回(成功名列表, 失败列表)。"""
        registered = []
        failures = []
        for spec in specs:
            try:
                tool = self.register(spec, source=source)
                registered.append(tool.name)
            except Exception as exc:
                name = ""
                try:
                    name = (spec.get("function") or {}).get("name", "")
                except Exception:
                    pass
                failures.append((name, str(exc)))
        return registered, failures

    def unregister(self, name):
        with self._lock:
            return self._tools.pop(name, None) is not None

    def unregister_source(self, source):
        with self._lock:
            names = [name for name, tool in self._tools.items()
                     if tool.source == source]
            for name in names:
                del self._tools[name]
        return names

    def get(self, name):
        with self._lock:
            return self._tools.get(name)

    def names(self):
        with self._lock:
            return list(self._tools)

    def specs(self, allowed=None):
        """返回工具声明副本；allowed为空集合时返回空表。"""
        with self._lock:
            tools = list(self._tools.values())
        if allowed is not None:
            wanted = {str(name).lower() for name in allowed}
            tools = [tool for tool in tools if tool.name.lower() in wanted]
        return [copy.deepcopy(tool.spec) for tool in tools]

    def call(self, name, args, ctx=None):
        """执行已注册工具；返回(是否成功, 文本结果)。"""
        tool = self.get(name)
        if tool is None:
            return False, f"未知工具：{name}"
        if tool.handler is None:
            return False, f"工具未实现：{name}"
        try:
            result = tool.handler(args or {}, ctx or {})
            if result is None:
                return True, ""
            if isinstance(result, str):
                return True, result
            return True, str(result)
        except Exception as exc:
            return False, f"工具执行失败：{name}：{exc}"


_DEFAULT_REGISTRY = None


def default_registry():
    """进程内默认注册表：首次调用时装入内置工具。"""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        registry = ToolRegistry()
        for spec in BUILTIN_TOOLS:
            registry.register(spec, source="builtin")
        _DEFAULT_REGISTRY = registry
    return _DEFAULT_REGISTRY