#!/usr/bin/env python3
"""把已解包的Agent Plugins插件目录打成独立deb。

只负责打包，不安装、不重启服务，也不写插件数据目录：
  - 包名：nopass-agent-plugin-<plugin.json里的name>
  - 版本：默认取plugin.json的version，可用--version覆盖
  - 文件：插件目录原样铺到/opt/nopass-agent/plugins/<name>/
  - 运行数据：/var/lib/nopass-agent/plugins/<name>/由运行时创建并在升级时保留
  - 默认只依赖python3-nopass-agent，不写死核心版本；核心包不反向依赖插件

用法：
  python3 packaging/build_plugin_deb.py <插件目录> [--out DIR]
      [--arch all] [--version VER] [--depends "python3-nopass-agent"]
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("NOPASS_SRC", "").strip() or os.path.join(
    os.path.dirname(HERE), "src"
)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from agent_plugins import load_plugin  # noqa: E402

PLUGIN_DEST_ROOT = "/opt/nopass-agent/plugins"
IGNORE_NAMES = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache",
                ".DS_Store"}
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
_VER_RE = re.compile(r"^[0-9][A-Za-z0-9.+~-]*$")


def _within(root, path):
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(path)
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def _check_symlinks(root):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for item in dirnames + filenames:
            full = os.path.join(dirpath, item)
            if os.path.islink(full) and not _within(root, full):
                raise SystemExit(f"插件包含逃出根目录的符号链接：{full}")


def _one_line(text):
    return " ".join(str(text or "").split())


def _normalize_modes(root):
    """插件装好后服务账号需要能读：目录0755，普通文件0644，原可执行文件0755。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            mode = os.stat(path).st_mode
            os.chmod(path, 0o755 if mode & 0o111 else 0o644)


def build_plugin_deb(plugin_dir, out_dir=None, version=None, arch="all",
                     depends="python3-nopass-agent", work_dir=None):
    if not plugin_dir or not os.path.isdir(plugin_dir):
        raise SystemExit(f"插件目录不存在：{plugin_dir}")
    plugin = load_plugin(plugin_dir)
    if plugin.issues:
        raise SystemExit(
            "插件存在组件问题，先修复再打包：\n- " + "\n- ".join(plugin.issues))

    pkg = f"nopass-agent-plugin-{plugin.name}"
    if not _PKG_RE.fullmatch(pkg):
        raise SystemExit(f"Debian包名不合法：{pkg}")
    ver = str(version or plugin.manifest.get("version") or "").strip()
    if not ver:
        raise SystemExit("plugin.json缺少version，且未通过--version指定")
    if not _VER_RE.fullmatch(ver):
        raise SystemExit(
            f"Debian版本号不合法：{ver!r}（需以数字开头，只含数字、字母和.+~-）")
    if not isinstance(arch, str) or not re.fullmatch(r"[a-z0-9-]+", arch):
        raise SystemExit(f"Architecture不合法：{arch!r}")
    depends = _one_line(depends)
    if not depends:
        raise SystemExit("Depends不能为空")

    plugin_real = os.path.realpath(plugin_dir)
    _check_symlinks(plugin_real)
    work_base = work_dir or os.environ.get("NOPASS_WORK_DIR") or "/var/tmp"
    os.makedirs(work_base, exist_ok=True)
    work = tempfile.mkdtemp(prefix="nopass-plugin-deb-", dir=work_base)
    try:
        root = os.path.join(work, "root")
        dest = os.path.join(root, PLUGIN_DEST_ROOT.lstrip("/"), plugin.name)
        os.makedirs(os.path.dirname(dest), exist_ok=True)

        def ignore(_src, names):
            return [name for name in names if name in IGNORE_NAMES]

        shutil.copytree(plugin_real, dest, symlinks=True, ignore=ignore)
        _normalize_modes(dest)
        os.makedirs(os.path.join(root, "DEBIAN"), exist_ok=True)
        desc = _one_line(
            plugin.display_name + " - " + (plugin.manifest.get("description") or "")
            if plugin.manifest.get("description") else plugin.display_name)
        control = (
            f"Package: {pkg}\n"
            f"Version: {ver}\n"
            f"Architecture: {arch}\n"
            f"Maintainer: nopass-agent <root@localhost>\n"
            f"Depends: {depends}\n"
            f"Description: {desc}\n"
        )
        with open(os.path.join(root, "DEBIAN", "control"), "w",
                  encoding="utf-8") as fh:
            fh.write(control)

        out_dir = out_dir or os.getcwd()
        os.makedirs(out_dir, exist_ok=True)
        deb = os.path.join(out_dir, f"{pkg}_{ver}_{arch}.deb")
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "--build", root, deb],
            check=True,
        )
        return deb
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="构建Agent Plugins独立deb")
    parser.add_argument("plugin_dir", help="已解包的插件根目录（含plugin.json）")
    parser.add_argument("--out", default=None, help="输出目录，默认当前目录")
    parser.add_argument("--version", default=None, help="覆盖Debian版本号")
    parser.add_argument("--arch", default="all", help="Architecture，默认all")
    parser.add_argument("--depends", default="python3-nopass-agent",
                        help="Depends字段，默认python3-nopass-agent")
    parser.add_argument("--work-dir", default=None, help="临时构建目录")
    args = parser.parse_args(argv)
    deb = build_plugin_deb(
        args.plugin_dir, out_dir=args.out, version=args.version,
        arch=args.arch, depends=args.depends, work_dir=args.work_dir,
    )
    print(f"built: {deb} ({os.path.getsize(deb)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())