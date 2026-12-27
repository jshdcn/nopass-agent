"""Agent Plugins 1.1加载器：manifest校验、组件发现与配置校验。

本模块只负责插件包进入运行时之前的“读与校验”：
  - plugin.json 的封闭schema和插件名约束
  - skills/、mcp.json、hooks.json 固定位置发现
  - 包内路径containment、PLUGIN_ROOT/PLUGIN_DATA占位符
  - 单个组件/服务/事件/服务条目的失败隔离

不负责启动MCP连接、执行hooks或把Skills注入模型；这些分别由后续模块处理。
规范版本：https://agent-plugins.org/specification（1.1.0）
"""
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json"
HOOKS_SCHEMA = "https://agent-plugins.org/schemas/1.1.0/hooks.schema.json"

DEFAULT_PLUGIN_DIR = "/opt/nopass-agent/plugins"
DEFAULT_PLUGIN_DATA_DIR = "/var/lib/nopass-agent/plugins"

HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
)

MANIFEST_FIELDS = frozenset({
    "$schema", "name", "displayName", "version", "description", "author",
    "homepage", "repository", "license", "privacyPolicyUrl",
    "termsOfServiceUrl", "keywords", "extensions",
})
AUTHOR_FIELDS = frozenset({"name", "email", "url"})
MCP_TOP_FIELDS = frozenset({"$schema", "mcpServers"})
MCP_SERVER_FIELDS = {
    "stdio": frozenset({"type", "command", "args", "env", "cwd", "extensions"}),
    "streamable-http": frozenset({"type", "url", "headers", "extensions"}),
    "sse": frozenset({"type", "url", "headers", "extensions"}),
}
HOOKS_TOP_FIELDS = frozenset({"$schema", "hooks"})
HOOK_HANDLER_FIELDS = frozenset({"command", "args", "extensions"})

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
_SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PLACEHOLDER_RE = re.compile(r"\$\{PLUGIN_ROOT\}|\$\{PLUGIN_DATA\}")


class PluginLoadError(Exception):
    """插件包本身不可用：manifest缺失、非法或路径逃逸。"""


@dataclass
class Skill:
    name: str
    path: str
    root: str
    description: str = ""


@dataclass
class Plugin:
    root: str
    manifest: dict
    name: str
    display_name: str
    data_dir: str
    skills: dict = field(default_factory=dict)
    mcp_servers: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    disabled_components: set = field(default_factory=set)
    issues: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def _is_within(root, path):
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(path)
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def _check_path_inside(root, path, where, issues):
    if not _is_within(root, path):
        issues.append(f"{where} 解析后逃出插件根目录：{path}")
        return False
    return True


def _is_regular_inside(root, path):
    return _is_within(root, path) and os.path.isfile(path)


def _validate_plugin_name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        return "name 必须是1-64个字符的字符串"
    if not _PLUGIN_NAME_RE.fullmatch(name):
        return "name 只能包含小写字母、数字、连字符和点，且首尾必须是字母或数字"
    if "--" in name or ".." in name:
        return "name 不能包含连续的--或.."
    return ""


def _validate_extensions(value, where):
    if not isinstance(value, dict):
        return f"{where}.extensions 必须是对象"
    for namespace, item in value.items():
        if not isinstance(namespace, str) or not isinstance(item, dict):
            return f"{where}.extensions.{namespace} 的值必须是对象"
    return ""


def _validate_manifest(data, warnings):
    if not isinstance(data, dict):
        raise PluginLoadError("plugin.json 顶层必须是对象")
    unknown = sorted(k for k in data if k not in MANIFEST_FIELDS)
    for key in unknown:
        warnings.append(f"忽略未知的 plugin.json 字段：{key}")

    schema = data.get("$schema")
    if schema != PLUGIN_SCHEMA:
        if not isinstance(schema, str) or not schema:
            raise PluginLoadError("plugin.json 缺少合法的 $schema")
        raise PluginLoadError(f"不支持的 Agent Plugins 版本：{schema}")

    err = _validate_plugin_name(data.get("name"))
    if err:
        raise PluginLoadError(err)

    for key in ("displayName", "version", "description", "homepage",
                "repository", "license", "privacyPolicyUrl",
                "termsOfServiceUrl"):
        if key in data and not isinstance(data[key], str):
            raise PluginLoadError(f"plugin.json 字段 {key} 必须是字符串")

    if "author" in data:
        author = data["author"]
        if not isinstance(author, dict):
            raise PluginLoadError("plugin.json 字段 author 必须是对象")
        extra = set(author) - AUTHOR_FIELDS
        if extra:
            raise PluginLoadError(
                f"plugin.json 的 author 含未知字段：{', '.join(sorted(extra))}")
        for key, value in author.items():
            if not isinstance(value, str):
                raise PluginLoadError(f"plugin.json 的 author.{key} 必须是字符串")

    if "keywords" in data:
        keywords = data["keywords"]
        if not isinstance(keywords, list) or any(
                not isinstance(item, str) for item in keywords):
            raise PluginLoadError("plugin.json 字段 keywords 必须是字符串数组")

    if "extensions" in data:
        err = _validate_extensions(data["extensions"], "plugin.json")
        if err:
            raise PluginLoadError(err)

    return {key: value for key, value in data.items() if key in MANIFEST_FIELDS}


def _parse_scalar(raw):
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] == '"':
        try:
            return json.loads(raw)
        except ValueError:
            return raw.strip('"')
    if raw[0] == "'" and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1].replace("''", "'")
    return raw


def _parse_frontmatter(content):
    """解析 Agent Skills 必需的 YAML frontmatter 的最小必要子集。"""
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md 缺少 frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("SKILL.md frontmatter 未闭合")
    fields = {}
    i = 1
    while i < end:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            i += 1
            continue
        if ":" not in line:
            raise ValueError(f"SKILL.md frontmatter 无法解析：{line[:80]}")
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise ValueError("SKILL.md frontmatter 字段名为空")
        if value in ("|", ">"):
            block = []
            i += 1
            while i < end and (not lines[i].strip() or lines[i][0].isspace()):
                block.append(lines[i].lstrip())
                i += 1
            joiner = "\n" if value == "|" else " "
            fields[key] = joiner.join(x.strip() for x in block).strip()
            continue
        fields[key] = _parse_scalar(value)
        i += 1
    return fields


def _validate_skill(skill_root, skill_file):
    with open(skill_file, "r", encoding="utf-8") as fh:
        fields = _parse_frontmatter(fh.read())
    name = fields.get("name")
    desc = fields.get("description")
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise ValueError("skill name 必须是1-64个字符")
    if not _SKILL_NAME_RE.fullmatch(name) or "--" in name:
        raise ValueError(f"skill name 非法：{name!r}")
    if name != os.path.basename(os.path.normpath(skill_root)):
        raise ValueError(f"skill name 与目录名不一致：{name}")
    if not isinstance(desc, str) or not desc.strip() or len(desc) > 1024:
        raise ValueError("skill description 必须是1-1024个非空字符")
    return name, desc


def _discover_skills(plugin):
    path = os.path.join(plugin.root, "skills")
    if not os.path.lexists(path):
        return
    if not _is_within(plugin.root, path):
        plugin.disabled_components.add("skills")
        plugin.issues.append("skills/ 解析后逃出插件根目录")
        return
    if not os.path.isdir(path):
        plugin.disabled_components.add("skills")
        plugin.issues.append("skills/ 不是目录")
        return
    for entry in sorted(os.scandir(path), key=lambda item: item.name):
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue
        if not _is_within(plugin.root, entry.path):
            plugin.issues.append(f"跳过逃出插件根目录的skill目录：{entry.name}")
            continue
        skill_md = os.path.join(entry.path, "SKILL.md")
        if not _is_regular_inside(plugin.root, skill_md):
            if os.path.lexists(skill_md):
                plugin.issues.append(f"跳过非法skill文件：{entry.name}/SKILL.md")
            continue
        try:
            name, desc = _validate_skill(entry.path, skill_md)
        except Exception as exc:
            plugin.issues.append(f"跳过无效skill {entry.name}：{exc}")
            continue
        plugin.skills[name] = Skill(
            name=name, path=os.path.realpath(skill_md),
            root=os.path.realpath(entry.path), description=desc,
        )


def _is_loopback_host(host):
    if (host or "").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address((host or "").strip("[]")).is_loopback
    except ValueError:
        return False


def _validate_url(url):
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return "url 必须是非空且不含空白的字符串"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "url 必须是绝对HTTP或HTTPS URL"
    if parts.username is not None or parts.password is not None:
        return "url 不能包含用户信息"
    if parts.fragment:
        return "url 不能包含fragment"
    try:
        parts.port
    except ValueError:
        return "url 端口非法"
    if parts.scheme == "http" and not _is_loopback_host(parts.hostname):
        return "非loopback的URL必须使用HTTPS"
    return ""


def _validate_headers(headers):
    if not isinstance(headers, dict):
        return "headers 必须是对象"
    seen = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name):
            return f"headers 名称非法：{name!r}"
        if name.lower() in seen:
            return f"headers 名称重复（大小写不敏感）：{name}"
        seen.add(name.lower())
        if not isinstance(value, str) or "\r" in value or "\n" in value:
            return f"headers.{name} 必须是单行字符串"
    return ""


def _validate_command(command, root, where):
    if not isinstance(command, str) or not command or "\x00" in command:
        return f"{where}.command 必须是非空字符串"
    if command.startswith("./"):
        if len(command) <= 2:
            return f"{where}.command 缺少可执行文件名"
        if not _is_within(root, os.path.join(root, command)):
            return f"{where}.command 解析后逃出插件根目录"
        return ""
    if "/" in command or "\\" in command or any(ch.isspace() for ch in command):
        return f"{where}.command 必须是单个可执行名或以./开头的插件内路径"
    return ""


def _validate_cwd(cwd, root, data_dir, where):
    if not isinstance(cwd, str) or not cwd:
        return f"{where}.cwd 必须是非空字符串"
    if cwd.startswith("./"):
        base, rel = root, cwd[2:]
    elif cwd == "${PLUGIN_ROOT}" or cwd.startswith("${PLUGIN_ROOT}/"):
        base, rel = root, cwd[len("${PLUGIN_ROOT}"):].lstrip("/")
    elif cwd == "${PLUGIN_DATA}" or cwd.startswith("${PLUGIN_DATA}/"):
        base, rel = data_dir, cwd[len("${PLUGIN_DATA}"):].lstrip("/")
    else:
        return f"{where}.cwd 必须是以./、${{PLUGIN_ROOT}}或${{PLUGIN_DATA}}开头的路径"
    target = os.path.join(base, rel) if rel else base
    if not _is_within(base, target):
        return f"{where}.cwd 解析后逃出对应根目录"
    return ""


def _validate_args(args, where):
    if args is not None and (
            not isinstance(args, list)
            or any(not isinstance(item, str) for item in args)):
        return f"{where}.args 必须是字符串数组"
    return ""


def _validate_server(name, server, root, data_dir):
    where = f"mcpServers.{name}"
    if not isinstance(server, dict):
        return f"{where} 必须是对象"
    transport = server.get("type")
    if transport not in MCP_SERVER_FIELDS:
        return f"{where}.type 不受支持或缺失"
    allowed = MCP_SERVER_FIELDS[transport]
    extra = set(server) - allowed
    if extra:
        return f"{where} 含未知字段：{', '.join(sorted(extra))}"
    if "extensions" in server:
        err = _validate_extensions(server["extensions"], where)
        if err:
            return err
    if transport == "stdio":
        if not isinstance(server.get("command"), str):
            return f"{where}.command 必须是字符串"
        err = _validate_command(server["command"], root, where)
        if err:
            return err
        if "args" in server:
            err = _validate_args(server["args"], where)
            if err:
                return err
        if "cwd" in server:
            err = _validate_cwd(server["cwd"], root, data_dir, where)
            if err:
                return err
        if "env" in server:
            env = server["env"]
            if not isinstance(env, dict):
                return f"{where}.env 必须是对象"
            for key, value in env.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    return f"{where}.env 的键和值必须是字符串"
                if key in ("PLUGIN_ROOT", "PLUGIN_DATA"):
                    return f"{where}.env 不能设置保留变量 {key}"
        return ""
    err = _validate_url(server.get("url"))
    if err:
        return f"{where}.url {err}"
    if "headers" in server:
        err = _validate_headers(server["headers"])
        if err:
            return f"{where}.{err}"
    return ""


def _discover_mcp(plugin):
    path = os.path.join(plugin.root, "mcp.json")
    if not os.path.lexists(path):
        return
    if not _is_within(plugin.root, path) or not os.path.isfile(path):
        plugin.disabled_components.add("mcp")
        plugin.issues.append("mcp.json 必须是插件根目录内的普通文件")
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        plugin.disabled_components.add("mcp")
        plugin.issues.append(f"mcp.json 无法解析：{exc}")
        return
    if not isinstance(data, dict) or set(data) - MCP_TOP_FIELDS:
        plugin.disabled_components.add("mcp")
        plugin.issues.append("mcp.json 顶层必须是只含 $schema 和 mcpServers 的对象")
        return
    if data.get("$schema") != MCP_SCHEMA:
        plugin.disabled_components.add("mcp")
        plugin.issues.append(f"mcp.json 的 $schema 不受支持或与 plugin.json 不一致")
        return
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        plugin.disabled_components.add("mcp")
        plugin.issues.append("mcp.json 的 mcpServers 必须是对象")
        return
    for name, server in servers.items():
        err = _validate_server(name, server, plugin.root, plugin.data_dir)
        if err:
            plugin.issues.append(f"跳过无效MCP配置 {name}：{err}")
            continue
        plugin.mcp_servers[name] = dict(server)


def _validate_hook_handler(handler, root, where):
    if not isinstance(handler, dict):
        return f"{where} 必须是对象"
    extra = set(handler) - HOOK_HANDLER_FIELDS
    if extra:
        return f"{where} 含未知字段：{', '.join(sorted(extra))}"
    if not isinstance(handler.get("command"), str):
        return f"{where}.command 必须是字符串"
    err = _validate_command(handler["command"], root, where)
    if err:
        return err
    if "args" in handler:
        err = _validate_args(handler["args"], where)
        if err:
            return err
    if "extensions" in handler:
        err = _validate_extensions(handler["extensions"], where)
        if err:
            return err
    return ""


def _discover_hooks(plugin):
    path = os.path.join(plugin.root, "hooks.json")
    if not os.path.lexists(path):
        return
    if not _is_within(plugin.root, path) or not os.path.isfile(path):
        plugin.disabled_components.add("hooks")
        plugin.issues.append("hooks.json 必须是插件根目录内的普通文件")
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        plugin.disabled_components.add("hooks")
        plugin.issues.append(f"hooks.json 无法解析：{exc}")
        return
    if not isinstance(data, dict) or set(data) - HOOKS_TOP_FIELDS:
        plugin.disabled_components.add("hooks")
        plugin.issues.append("hooks.json 顶层必须是只含 $schema 和 hooks 的对象")
        return
    if data.get("$schema") != HOOKS_SCHEMA:
        plugin.disabled_components.add("hooks")
        plugin.issues.append("hooks.json 的 $schema 不受支持或与 plugin.json 不一致")
        return
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        plugin.disabled_components.add("hooks")
        plugin.issues.append("hooks.json 的 hooks 必须是对象")
        return
    for event, handlers in hooks.items():
        if event not in HOOK_EVENTS:
            plugin.issues.append(f"跳过未知的hook事件：{event}")
            continue
        if not isinstance(handlers, list) or not handlers:
            plugin.issues.append(f"跳过无效的hook事件 {event}：handlers 必须是非空数组")
            continue
        valid = []
        for index, handler in enumerate(handlers):
            err = _validate_hook_handler(handler, plugin.root,
                                         f"hooks.{event}[{index}]")
            if err:
                plugin.issues.append(f"跳过无效hook {event}[{index}]：{err}")
                continue
            valid.append(dict(handler))
        if valid:
            plugin.hooks[event] = valid


def _load_manifest(root):
    path = os.path.join(root, "plugin.json")
    if not os.path.lexists(path):
        raise PluginLoadError("缺少 plugin.json")
    if not _is_within(root, path):
        raise PluginLoadError("plugin.json 解析后逃出插件根目录")
    if not os.path.isfile(path):
        raise PluginLoadError("plugin.json 不是普通文件")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise PluginLoadError(f"plugin.json 无法读取：{exc}")
    except ValueError as exc:
        raise PluginLoadError(f"plugin.json 不是合法JSON：{exc}")
    return data


def load_plugin(path, data_root=None):
    """加载一个插件目录；manifest错误抛PluginLoadError，组件错误记入issues。"""
    if not path or not os.path.isdir(path):
        raise PluginLoadError(f"插件目录不存在：{path}")
    root = os.path.realpath(path)
    warnings = []
    manifest = _validate_manifest(_load_manifest(root), warnings)
    name = manifest["name"]
    data_root = os.path.realpath(data_root) if data_root else DEFAULT_PLUGIN_DATA_DIR
    data_dir = os.path.join(data_root, name)
    plugin = Plugin(
        root=root,
        manifest=manifest,
        name=name,
        display_name=manifest.get("displayName") or name,
        data_dir=data_dir,
        warnings=warnings,
    )
    _discover_skills(plugin)
    _discover_mcp(plugin)
    _discover_hooks(plugin)
    return plugin


def discover_plugins(plugin_dir=None, data_root=None):
    """扫描插件根目录下的直接子目录；返回 ({name: Plugin}, [(path, error)])。"""
    base = plugin_dir or DEFAULT_PLUGIN_DIR
    plugins = {}
    failures = []
    if not os.path.isdir(base):
        return plugins, failures
    for entry in sorted(os.scandir(base), key=lambda item: item.name):
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue
        try:
            plugin = load_plugin(entry.path, data_root=data_root)
        except PluginLoadError as exc:
            failures.append((entry.path, str(exc)))
            continue
        if plugin.name in plugins:
            failures.append((entry.path, f"插件名重复：{plugin.name}"))
            continue
        plugins[plugin.name] = plugin
    return plugins, failures


def expand_plugin_vars(value, root, data_dir):
    """按规范单次、非递归展开${PLUGIN_ROOT}/${PLUGIN_DATA}。"""
    mapping = {
        "${PLUGIN_ROOT}": root,
        "${PLUGIN_DATA}": data_dir,
    }
    return _PLACEHOLDER_RE.sub(lambda match: mapping[match.group(0)], value)


def expanded_mcp_server(server, root, data_dir):
    """返回给MCP客户端使用的展开后配置；不修改原对象。"""
    out = dict(server)
    if out.get("type") == "stdio":
        if "args" in out:
            out["args"] = [expand_plugin_vars(x, root, data_dir)
                           for x in out["args"]]
        if "env" in out:
            out["env"] = {k: expand_plugin_vars(v, root, data_dir)
                          for k, v in out["env"].items()}
        if "cwd" in out:
            out["cwd"] = expand_plugin_vars(out["cwd"], root, data_dir)
    return out


def expanded_hook_handler(handler, root, data_dir):
    """返回给hook执行器的展开后配置；不修改原对象。"""
    out = dict(handler)
    if "args" in out:
        out["args"] = [expand_plugin_vars(x, root, data_dir)
                       for x in out["args"]]
    return out


def plugin_subprocess_env(root, data_dir, configured_env=None, base_env=None):
    """构造插件子进程环境：配置env覆盖基础环境，最后写保留变量。"""
    env = dict(os.environ if base_env is None else base_env)
    if configured_env:
        expanded = {key: expand_plugin_vars(value, root, data_dir)
                    for key, value in configured_env.items()}
        env.update(expanded)
    env["PLUGIN_ROOT"] = root
    env["PLUGIN_DATA"] = data_dir
    return env