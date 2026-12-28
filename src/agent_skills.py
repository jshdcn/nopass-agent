"""Agent Skills完整加载器、索引与渐进式披露。

Agent Skills格式以 https://agentskills.io/specification 为准：
  - SKILL.md 由YAML frontmatter和Markdown正文组成
  - 必需字段：name、description；可选：license、compatibility、metadata、allowed-tools
  - name约束与父目录名一致；description最长1024字符
  - scripts/、references/、assets/等文件按需读取，不随元数据索引全量注入
  - 向模型只暴露技能元数据索引，激活时再返回完整SKILL.md和资源路径
"""
import os
import re
from dataclasses import dataclass, field

SKILL_FILE = "SKILL.md"
MAX_NAME_LEN = 64
MAX_DESCRIPTION_LEN = 1024
MAX_COMPATIBILITY_LEN = 500
MAX_RESOURCE_BYTES = 256 * 1024

_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SkillLoadError(ValueError):
    """SKILL.md或技能目录不符合Agent Skills规范。"""


class SkillError(Exception):
    """技能索引或资源访问错误。"""


@dataclass
class Skill:
    name: str
    path: str
    root: str
    description: str = ""
    license: str = ""
    compatibility: str = ""
    metadata: dict = field(default_factory=dict)
    allowed_tools: str = ""
    body: str = ""
    resources: list = field(default_factory=list)
    plugin: str = ""
    extra: dict = field(default_factory=dict)

    def read_resource(self, relative_path, max_bytes=MAX_RESOURCE_BYTES):
        """读取技能目录内文件；拒绝绝对路径、..、符号链接逃逸和二进制。"""
        if not isinstance(relative_path, str) or not relative_path:
            raise SkillError("resource必须是非空相对路径")
        if os.path.isabs(relative_path) or "\x00" in relative_path:
            raise SkillError(f"resource必须是技能内相对路径：{relative_path!r}")
        if relative_path.replace("\\", "/").startswith("../") or \
                "/../" in relative_path.replace("\\", "/"):
            raise SkillError(f"resource不能逃出技能目录：{relative_path!r}")
        root = os.path.realpath(self.root)
        target = os.path.realpath(os.path.join(root, relative_path))
        try:
            within = os.path.commonpath([root, target]) == root
        except ValueError:
            within = False
        if not within:
            raise SkillError(f"resource解析后逃出技能目录：{relative_path!r}")
        if not os.path.isfile(target):
            raise SkillError(f"resource不存在或不是普通文件：{relative_path}")
        try:
            size = os.path.getsize(target)
        except OSError as exc:
            raise SkillError(f"resource无法读取：{exc}")
        if max_bytes is not None and size > max_bytes:
            raise SkillError(
                f"resource过大：{relative_path}（{size}字节，上限{max_bytes}）")
        try:
            with open(target, "r", encoding="utf-8") as fh:
                return fh.read()
        except UnicodeDecodeError:
            raise SkillError(f"resource不是UTF-8文本：{relative_path}")
        except OSError as exc:
            raise SkillError(f"resource读取失败：{exc}")

    def activation_text(self, resource=None):
        """激活技能：返回完整SKILL.md说明；传resource时只返回该文件。"""
        if resource is not None:
            content = self.read_resource(resource)
            return f"# Skill资源: {self.name}/{resource}\n\n{content}"
        lines = [f'<skill_content name="{self.name}">',
                 f"# Skill: {self.name}",
                 f"description: {self.description}"]
        if self.license:
            lines.append(f"license: {self.license}")
        if self.compatibility:
            lines.append(f"compatibility: {self.compatibility}")
        if self.allowed_tools:
            lines.append(f"allowed-tools: {self.allowed_tools}")
        if self.metadata:
            lines.append("metadata:")
            for key in sorted(self.metadata):
                lines.append(f"  {key}: {self.metadata[key]}")
        lines.extend(["", "## Instructions", self.body.rstrip() or "（无正文）"])
        lines.extend([
            "",
            f"Skill directory: {self.root}",
            "Relative paths in this skill are relative to the skill directory.",
        ])
        if self.resources:
            lines.extend(["", "<skill_resources>"])
            for rel_path in self.resources:
                lines.append(f"<file>{rel_path}</file>")
            lines.extend([
                "</skill_resources>",
                "",
                f"需要读取参考文件时调用use_skill(name=\"{self.name}\", "
                "resource=\"<上面的相对路径>\")。",
            ])
        lines.append("</skill_content>")
        return "\n".join(lines)


def _is_within(root, path):
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def _strip_inline_comment(raw):
    quote = None
    escaped = False
    cut = len(raw)
    for index, ch in enumerate(raw):
        if quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if index + 1 < len(raw) and raw[index + 1] == "'":
                    continue
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "#" and (index == 0 or raw[index - 1].isspace()):
                cut = index
                break
    return raw[:cut].strip()


def _parse_scalar(raw, where):
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] == '"':
        if len(raw) < 2 or not raw.endswith('"'):
            raise SkillLoadError(f"{where}双引号字符串未闭合")
        try:
            import json
            value = json.loads(raw)
        except ValueError as exc:
            raise SkillLoadError(f"{where}双引号字符串非法：{exc}")
        if not isinstance(value, str):
            raise SkillLoadError(f"{where}必须是字符串")
        return value
    if raw[0] == "'":
        if len(raw) < 2 or not raw.endswith("'"):
            raise SkillLoadError(f"{where}单引号字符串未闭合")
        return raw[1:-1].replace("''", "'")
    if raw in ("null", "Null", "NULL", "~"):
        return None
    return raw


def _parse_frontmatter(text):
    """解析Agent Skills frontmatter的YAML必要子集，返回(fields, body)。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError("SKILL.md缺少frontmatter")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        raise SkillLoadError("SKILL.md frontmatter未闭合")
    front = lines[1:end]
    body = "\n".join(lines[end + 1:])
    fields = {}
    current = None
    metadata_indent = None
    i = 0
    while i < len(front):
        line = front[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line.startswith("\t"):
            raise SkillLoadError("SKILL.md frontmatter不能使用tab缩进")
        if line[0].isspace():
            if current != "metadata":
                raise SkillLoadError(f"SKILL.md frontmatter无法解析：{line[:80]}")
            indent = len(line) - len(line.lstrip(" "))
            if metadata_indent is None:
                metadata_indent = indent
            elif indent != metadata_indent:
                raise SkillLoadError("metadata不支持嵌套映射或缩进不一致")
            stripped = line.strip()
            if stripped.startswith("- ") or ":" not in stripped:
                raise SkillLoadError(f"metadata必须是字符串键值映射：{stripped[:80]}")
            key, raw = stripped.split(":", 1)
            key = key.strip()
            if not key:
                raise SkillLoadError("metadata键不能为空")
            if key in fields["metadata"]:
                raise SkillLoadError(f"metadata键重复：{key}")
            raw = _strip_inline_comment(raw)
            if raw in ("|", "|-", "|+", ">", ">-", ">+"):
                raise SkillLoadError(f"metadata.{key}不支持块字符串")
            value = _parse_scalar(raw, f"metadata.{key}")
            if not isinstance(value, str):
                raise SkillLoadError(f"metadata.{key}必须是字符串")
            fields["metadata"][key] = value
            i += 1
            continue

        current = None
        metadata_indent = None
        if ":" not in line:
            raise SkillLoadError(f"SKILL.md frontmatter无法解析：{line[:80]}")
        key, raw = line.split(":", 1)
        key = key.strip()
        if not key:
            raise SkillLoadError("SKILL.md frontmatter字段名为空")
        if key in fields:
            raise SkillLoadError(f"SKILL.md frontmatter字段重复：{key}")
        raw = raw.strip()
        if key == "metadata" and raw == "":
            fields["metadata"] = {}
            current = "metadata"
            i += 1
            continue
        if key == "metadata" and raw == "{}":
            fields["metadata"] = {}
            i += 1
            continue
        if raw in ("|", "|-", "|+", ">", ">-", ">+"):
            style = raw[0]
            chomp = raw[1:] if len(raw) > 1 else ""
            block = []
            i += 1
            base_indent = None
            while i < len(front):
                nxt = front[i]
                if nxt.strip() == "":
                    block.append("")
                    i += 1
                    continue
                if not nxt[0].isspace():
                    break
                indent = len(nxt) - len(nxt.lstrip(" "))
                if base_indent is None:
                    base_indent = indent
                block.append(nxt[min(indent, base_indent):])
                i += 1
            while block and block[-1] == "":
                block.pop()
            if style == ">":
                value = " ".join(part.strip() for part in block if part.strip())
            else:
                value = "\n".join(block)
            if chomp == "+":
                value += "\n"
            elif chomp == "":
                value += "\n"
            fields[key] = value
            continue
        raw = _strip_inline_comment(raw)
        if raw == "":
            fields[key] = ""
        else:
            fields[key] = _parse_scalar(raw, key)
        i += 1
    return fields, body


def _index_resources(skill_root):
    resources = []
    for dirpath, dirnames, filenames in os.walk(skill_root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            real = os.path.realpath(path)
            if not _is_within(skill_root, real) or not os.path.isfile(real):
                continue
            rel = os.path.relpath(path, skill_root).replace(os.sep, "/")
            if rel == SKILL_FILE:
                continue
            resources.append(rel)
    return sorted(resources)


def _validate_fields(fields, skill_root):
    name = fields.get("name")
    if not isinstance(name, str) or not name:
        raise SkillLoadError("skill name必须是非空字符串")
    if len(name) > MAX_NAME_LEN:
        raise SkillLoadError(f"skill name不能超过{MAX_NAME_LEN}字符")
    if not _SKILL_NAME_RE.fullmatch(name):
        raise SkillLoadError(f"skill name非法：{name!r}")
    dir_name = os.path.basename(os.path.normpath(skill_root))
    if name != dir_name:
        raise SkillLoadError(f"skill name与目录名不一致：{name} != {dir_name}")

    desc = fields.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise SkillLoadError("skill description必须是非空字符串")
    if len(desc) > MAX_DESCRIPTION_LEN:
        raise SkillLoadError(
            f"skill description不能超过{MAX_DESCRIPTION_LEN}字符")

    if "license" in fields:
        license_value = fields["license"]
        if not isinstance(license_value, str):
            raise SkillLoadError("license必须是字符串")
    else:
        license_value = ""

    if "compatibility" in fields:
        compatibility = fields["compatibility"]
        if not isinstance(compatibility, str):
            raise SkillLoadError("compatibility必须是字符串")
        if not 1 <= len(compatibility) <= MAX_COMPATIBILITY_LEN:
            raise SkillLoadError(
                f"compatibility长度必须在1-{MAX_COMPATIBILITY_LEN}字符之间")
    else:
        compatibility = ""

    if "metadata" in fields:
        metadata = fields["metadata"]
        if not isinstance(metadata, dict):
            raise SkillLoadError("metadata必须是字符串键值映射")
        for key, value in metadata.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise SkillLoadError("metadata的键和值必须是字符串")
    else:
        metadata = {}

    if "allowed-tools" in fields:
        allowed_tools = fields["allowed-tools"]
        if not isinstance(allowed_tools, str):
            raise SkillLoadError("allowed-tools必须是字符串")
    else:
        allowed_tools = ""

    known = {"name", "description", "license", "compatibility",
             "metadata", "allowed-tools"}
    extra = {k: v for k, v in fields.items() if k not in known}
    return {
        "name": name,
        "description": desc,
        "license": license_value,
        "compatibility": compatibility,
        "metadata": dict(metadata),
        "allowed_tools": allowed_tools,
        "extra": extra,
    }


def load_skill(skill_root):
    """加载一个技能目录；不符合Agent Skills规范时抛SkillLoadError。"""
    if not skill_root or not os.path.isdir(skill_root):
        raise SkillLoadError(f"技能目录不存在：{skill_root}")
    root = os.path.realpath(skill_root)
    skill_md = os.path.join(root, SKILL_FILE)
    real_md = os.path.realpath(skill_md)
    if not _is_within(root, real_md):
        raise SkillLoadError("SKILL.md解析后逃出技能目录")
    if not os.path.isfile(real_md):
        raise SkillLoadError("缺少SKILL.md")
    try:
        with open(real_md, "r", encoding="utf-8") as fh:
            content = fh.read()
    except UnicodeDecodeError:
        raise SkillLoadError("SKILL.md不是UTF-8文本")
    except OSError as exc:
        raise SkillLoadError(f"SKILL.md无法读取：{exc}")
    fields, body = _parse_frontmatter(content)
    validated = _validate_fields(fields, root)
    return Skill(
        path=real_md,
        root=root,
        body=body,
        resources=_index_resources(root),
        **validated,
    )


def discover_skills(skills_dir):
    """发现目录下一层技能子目录；返回({name: Skill}, issues)。"""
    skills = {}
    issues = []
    if not os.path.isdir(skills_dir):
        return skills, issues
    base = os.path.realpath(skills_dir)
    for entry in sorted(os.scandir(base), key=lambda item: item.name):
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue
        real_entry = os.path.realpath(entry.path)
        if not _is_within(base, real_entry):
            issues.append(f"跳过逃出skills目录的skill：{entry.name}")
            continue
        try:
            skill = load_skill(entry.path)
        except SkillLoadError as exc:
            issues.append(f"跳过无效skill {entry.name}：{exc}")
            continue
        if skill.name in skills:
            issues.append(f"跳过重复skill名：{skill.name}")
            continue
        skills[skill.name] = skill
    return skills, issues


class SkillIndex:
    """跨插件技能索引：向模型暴露元数据，按需激活完整技能和资源。"""

    def __init__(self):
        self.skills = {}
        self.issues = []

    def add(self, skill):
        if not isinstance(skill, Skill):
            raise SkillError("只能加入Skill对象")
        if skill.name in self.skills:
            self.issues.append(f"跳过重复skill名：{skill.name}")
            return False
        self.skills[skill.name] = skill
        return True

    def add_plugin(self, plugin):
        for name in sorted(getattr(plugin, "skills", {})):
            skill = plugin.skills[name]
            if not getattr(skill, "plugin", ""):
                skill.plugin = getattr(plugin, "name", "")
            self.add(skill)
        return self

    def add_plugins(self, plugins):
        items = plugins.values() if isinstance(plugins, dict) else plugins
        for plugin in sorted(items, key=lambda item: getattr(item, "name", "")):
            self.add_plugin(plugin)
        return self

    def get(self, name):
        return self.skills.get(name)

    def names(self):
        return sorted(self.skills)

    def skill_names(self, plugin_names=None):
        """返回技能名；plugin_names为None表示全部，空集合表示没有可用插件。"""
        names = self.names()
        if plugin_names is None:
            return names
        allowed = {str(item).lower() for item in plugin_names}
        return [name for name in names
                if (self.skills[name].plugin or "").lower() in allowed]

    def render_prompt(self, plugin_names=None):
        """生成注入system prompt的技能元数据索引，不含SKILL.md正文。"""
        names = self.skill_names(plugin_names)
        if not names:
            return ""
        lines = [
            "## 可用技能",
            "下列技能只列出名称和描述。任务匹配时调用use_skill加载完整说明；"
            "需要读取技能内参考文件时再传resource参数。",
        ]
        for name in names:
            skill = self.skills[name]
            desc = " ".join(skill.description.split())
            plugin = f"（插件：{skill.plugin}）" if skill.plugin else ""
            lines.append(f"- {name}: {desc}{plugin}")
        return "\n".join(lines)

    def activate(self, name, resource=None):
        if not isinstance(name, str) or not name:
            raise SkillError("必须提供技能名称name")
        skill = self.get(name)
        if skill is None:
            raise SkillError(f"未知skill：{name}")
        return skill.activation_text(resource=resource)

    @staticmethod
    def tool_spec(tool_name="use_skill"):
        return {
            "type": "function",
            "function": {
                "name": tool_name,
                "description": (
                    "加载一个Agent Skill。任务匹配某个技能时先用name读取完整说明；"
                    "需要读取技能内references/scripts/assets文件时再传resource相对路径。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string",
                                 "description": "技能名称"},
                        "resource": {
                            "type": "string",
                            "description": "可选的技能内相对文件路径",
                        },
                    },
                    "required": ["name"],
                },
            },
        }

    def register_tool(self, registry, tool_name="use_skill", source="skills",
                      allow_plugin=None):
        """把use_skill注册进动态工具表；返回registry。"""
        def handler(args, ctx):
            args = args or {}
            name = args.get("name")
            skill = self.get(name) if isinstance(name, str) else None
            if (skill is not None and allow_plugin is not None
                    and not allow_plugin(skill.plugin, ctx or {})):
                raise SkillError(f"当前profile未启用技能所在插件：{skill.plugin}")
            return self.activate(name, args.get("resource"))

        registry.register(
            self.tool_spec(tool_name), handler=handler, source=source)
        return registry


def build_skill_index(plugins):
    """从插件集合构建全局技能索引；重名技能保留先加载者。"""
    return SkillIndex().add_plugins(plugins)