"""Agent Skills完整格式、资源读取、索引与模型注入回归。"""
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "agent_skills.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    _stub.load_profile_config = lambda *_a, **_k: {}
    _stub.profile_allows_shell = lambda cfg: False
    sys.modules["config"] = _stub

import agent_plugins as AP
import agent_skills as AS
import nopass_agent as PA
import tool_registry as TR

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


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def make_skill(root, dirname, frontmatter, body="\n# Body\n"):
    path = os.path.join(root, dirname, "SKILL.md")
    write(path, "---\n" + frontmatter + "\n---\n" + body)


full_fm = """name: pdf-processing
description: Extract PDF text, fill forms. Use when handling PDFs.
license: Apache-2.0
compatibility: Requires Python 3.14+
metadata:
  author: example-org
  version: "1.0"
allowed-tools: Bash(git:*) Read
unknown-field: kept
"""

tmp = tempfile.mkdtemp(prefix="skills-test-")
make_skill(tmp, "pdf-processing", full_fm, "\n## Steps\nUNIQUE_BODY_TEXT\n")
write(os.path.join(tmp, "pdf-processing", "references", "guide.md"), "REFERENCE_CONTENT\n")
write(os.path.join(tmp, "pdf-processing", "scripts", "run.sh"), "echo hi\n")

print("== 完整frontmatter与资源 ==")
skill = AS.load_skill(os.path.join(tmp, "pdf-processing"))
check("可选字段解析",
      skill.license == "Apache-2.0" and
      skill.compatibility == "Requires Python 3.14+" and
      skill.metadata == {"author": "example-org", "version": "1.0"} and
      skill.allowed_tools == "Bash(git:*) Read", skill)
check("未知字段保留在extra", skill.extra.get("unknown-field") == "kept", skill.extra)
check("正文保留", "UNIQUE_BODY_TEXT" in skill.body, skill.body)
check("资源索引包含references和scripts",
      "references/guide.md" in skill.resources and
      "scripts/run.sh" in skill.resources and
      "SKILL.md" not in skill.resources, skill.resources)
check("读取技能资源", skill.read_resource("references/guide.md") == "REFERENCE_CONTENT\n")
activation = skill.activation_text()
check("激活文本完整但不内联资源正文",
      "UNIQUE_BODY_TEXT" in activation and
      "metadata:" in activation and
      "references/guide.md" in activation and
      "REFERENCE_CONTENT" not in activation)
check("激活文本带技能目录与结构化标签",
      '<skill_content name="pdf-processing">' in activation and
      f"Skill directory: {skill.root}" in activation and
      "Relative paths in this skill are relative to the skill directory." in activation and
      "<skill_resources>" in activation and
      "<file>scripts/run.sh</file>" in activation and
      activation.rstrip().endswith("</skill_content>"), activation)
check("传resource只返回资源内容",
      "REFERENCE_CONTENT" in skill.activation_text("references/guide.md") and
      "UNIQUE_BODY_TEXT" not in skill.activation_text("references/guide.md"))
for bad_path in ("../outside.txt", "/etc/passwd", "", "missing.txt",
                 "references\\..\\..\\outside.txt"):
    try:
        skill.read_resource(bad_path)
        check(f"拒绝非法资源路径 {bad_path!r}", False)
    except AS.SkillError:
        check(f"拒绝非法资源路径 {bad_path!r}", True)

print("== 语法与规范边界 ==")
cases = {
    "bad-upper": ("name: Bad\ndescription: x", "name非法"),
    "bad--double": ("name: bad--double\ndescription: x", "name非法"),
    "bad-mismatch": ("name: other\ndescription: x", "目录名不一致"),
    "bad-desc-empty": ("name: bad-desc-empty\ndescription:  ", "description"),
    "bad-desc-long": ("name: bad-desc-long\ndescription: " + "x" * 1025,
                      "description"),
    "bad-compat-long": ("name: bad-compat-long\ndescription: x\ncompatibility: "
                        + "x" * 501, "compatibility"),
    "bad-compat-empty": ("name: bad-compat-empty\ndescription: x\ncompatibility: \"\"",
                         "compatibility"),
    "bad-meta-nested": ("name: bad-meta-nested\ndescription: x\nmetadata:\n  a:\n    b: c",
                        "metadata"),
    "bad-meta-list": ("name: bad-meta-list\ndescription: x\nmetadata:\n  - a",
                      "metadata"),
    "bad-dup": ("name: bad-dup\nname: bad-dup\ndescription: x", "重复"),
}
for dirname, (fm, keyword) in cases.items():
    make_skill(tmp, dirname, fm)
    try:
        AS.load_skill(os.path.join(tmp, dirname))
        check(f"拒绝非法skill {dirname}", False)
    except AS.SkillLoadError as exc:
        check(f"拒绝非法skill {dirname}", keyword in str(exc), str(exc))

# 块标量和注释、引号
make_skill(tmp, "quoted-skill", """name: 'quoted-skill'
description: "Line one\\nLine two"  # comment
metadata:
  author: 'O''Brien'
  note: plain text # trailing comment
licensed: yes
""", "\nBODY\n")
q = AS.load_skill(os.path.join(tmp, "quoted-skill"))
check("引号与行内注释解析",
      q.description == "Line one\nLine two" and
      q.metadata.get("author") == "O'Brien" and
      q.metadata.get("note") == "plain text", (q.description, q.metadata))

# 无frontmatter
bad_dir = os.path.join(tmp, "no-frontmatter")
write(os.path.join(bad_dir, "SKILL.md"), "plain markdown\n")
try:
    AS.load_skill(bad_dir)
    check("拒绝无frontmatter", False)
except AS.SkillLoadError:
    check("拒绝无frontmatter", True)

# 符号链接逃逸
outside = os.path.join(tmp, "outside.txt")
write(outside, "SECRET")
escape_dir = os.path.join(tmp, "escape-skill")
os.makedirs(os.path.join(escape_dir, "references"), exist_ok=True)
make_skill(tmp, "escape-skill", "name: escape-skill\ndescription: x")
os.symlink(outside, os.path.join(escape_dir, "references", "leak.txt"))
es = AS.load_skill(escape_dir)
check("逃出技能目录的符号链接不进资源索引",
      "references/leak.txt" not in es.resources, es.resources)
try:
    es.read_resource("references/leak.txt")
    check("拒绝读取逃逸符号链接", False)
except AS.SkillError:
    check("拒绝读取逃逸符号链接", True)

print("== 发现与重复 ==")
skills_root = os.path.join(tmp, "skills")
make_skill(skills_root, "good-skill", "name: good-skill\ndescription: good")
make_skill(skills_root, "bad-Upper", "name: bad-Upper\ndescription: bad")
# 深层技能不应被发现
make_skill(os.path.join(skills_root, "good-skill", "nested"), "deep-skill",
           "name: deep-skill\ndescription: deep")
found, issues = AS.discover_skills(skills_root)
check("只发现一层子目录技能",
      list(found) == ["good-skill"] and
      any("bad-Upper" in item for item in issues), (found.keys(), issues))

print("== 索引、提示词与use_skill ==")
plugin_dir = os.path.join(tmp, "plugin-demo")
write(os.path.join(plugin_dir, "plugin.json"),
      '{"$schema": "' + AP.PLUGIN_SCHEMA + '", "name": "demo-plugin"}')
make_skill(os.path.join(plugin_dir, "skills"), "summarize",
           "name: summarize\ndescription: Summarize documents. Use for summaries.")
write(os.path.join(plugin_dir, "skills", "summarize", "references", "rules.md"),
      "RULE_TEXT\n")
plugin = AP.load_plugin(plugin_dir, data_root=os.path.join(tmp, "data"))
check("插件加载完整skill", "summarize" in plugin.skills and
      plugin.skills["summarize"].plugin == "demo-plugin")

index = AS.build_skill_index([plugin])
prompt = index.render_prompt()
check("索引只包含元数据不含正文",
      "summarize" in prompt and "Summarize documents" in prompt and
      "demo-plugin" in prompt and "# Body" not in prompt and
      "Summary Body" not in prompt, prompt)
check("系统提示词可附加技能索引",
      "## 可用技能" in PA.build_system_prompt(skills_prompt=prompt) and
      "summarize" in PA.build_system_prompt(skills_prompt=prompt))

registry = TR.ToolRegistry()
index.register_tool(registry)
check("注册use_skill工具", "use_skill" in registry.names(), registry.names())
ok_call, activated = registry.call("use_skill", {"name": "summarize"})
check("use_skill返回完整技能", ok_call and "## Instructions" in activated,
      activated)
ok_ref, reference = registry.call(
    "use_skill", {"name": "summarize", "resource": "references/rules.md"})
check("use_skill按需读取资源",
      ok_ref and "RULE_TEXT" in reference and
      "summarize/references/rules.md" in reference, reference)
ok_bad, err = registry.call("use_skill", {"name": "missing"})
check("use_skill未知技能转错误", not ok_bad and "未知skill" in err, err)

# 重名技能保留先加载者并记录问题
plugin2_dir = os.path.join(tmp, "plugin-two")
write(os.path.join(plugin2_dir, "plugin.json"),
      '{"$schema": "' + AP.PLUGIN_SCHEMA + '", "name": "two-plugin"}')
make_skill(os.path.join(plugin2_dir, "skills"), "summarize",
           "name: summarize\ndescription: Second duplicate")
plugin2 = AP.load_plugin(plugin2_dir, data_root=os.path.join(tmp, "data"))
index2 = AS.build_skill_index([plugin, plugin2])
check("重名技能跳过并记录",
      index2.skills["summarize"].plugin == "demo-plugin" and
      any("重复skill" in item for item in index2.issues), index2.issues)

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    for item in bad:
        print("FAIL:", item)
    sys.exit(1)