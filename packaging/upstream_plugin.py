#!/usr/bin/env python3
"""按packaging/plugins.json清单打包上游Agent Plugins zip为nopass插件deb。

清单只记录来源锁定信息，本仓库不保存上游插件文件：
  - name：插件名（plugin.json里的name，同时决定deb包名）
  - repo：GitHub仓库owner/name
  - tag：上游Release tag
  - asset：Release资产里的zip文件名
  - sha256：该zip的sha256

打包时逐项下载（或从NOPASS_PLUGIN_CACHE_DIR读取同名缓存）并校验sha256，
安全解包后调用build_plugin_deb.py；deb版本使用主包版本（由调用方传入），
不改写上游插件自身的版本号。
"""
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import urllib.parse
import urllib.request
import zipfile

from build_plugin_deb import build_plugin_deb

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_plugins(list_path):
    """读取并校验插件清单，返回规范化后的条目列表。"""
    if not os.path.isfile(list_path):
        raise SystemExit(f"插件打包清单不存在：{list_path}")
    try:
        with open(list_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"插件打包清单无法解析：{list_path}：{exc}")
    if not isinstance(raw, list):
        raise SystemExit(f"插件打包清单必须是数组：{list_path}")
    entries = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise SystemExit(f"插件打包清单第{index + 1}项不是对象")
        entry = {}
        for key in ("name", "repo", "tag", "asset", "sha256"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(
                    f"插件打包清单第{index + 1}项缺少{key}")
            entry[key] = value.strip()
        name = entry["name"]
        if not _NAME_RE.match(name):
            raise SystemExit(f"插件名不合法：{name!r}")
        if name in seen:
            raise SystemExit(f"插件打包清单重复插件名：{name}")
        seen.add(name)
        asset = entry["asset"]
        if os.path.basename(asset) != asset or asset in (".", ".."):
            raise SystemExit(f"插件资产名不合法：{asset!r}")
        if not _SHA_RE.match(entry["sha256"]):
            raise SystemExit(f"插件{name}的sha256格式不合法")
        entry["sha256"] = entry["sha256"].lower()
        entries.append(entry)
    return entries


def _download(url, dest):
    req = urllib.request.Request(
        url, headers={"User-Agent": "nopass-agent-plugin-packager"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)


def _within(root, path):
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(path)
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def _safe_extract(zip_path, dest):
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.startswith("/") or os.path.isabs(name):
                raise SystemExit(f"上游zip含绝对路径条目：{name!r}")
            norm = os.path.normpath(name)
            if norm == ".." or norm.startswith("../"):
                raise SystemExit(f"上游zip含逃逸路径条目：{name!r}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise SystemExit(f"上游zip含符号链接条目：{name!r}")
            target = os.path.join(dest, norm)
            if not _within(dest, target):
                raise SystemExit(f"上游zip条目逃出解包目录：{name!r}")
        zf.extractall(dest)


def build_from_zip(zip_path, expected_sha256, out_dir, version,
                   expected_name=None):
    """校验zip摘要 -> 安全解包 -> 构建插件deb，返回deb路径。"""
    if not os.path.isfile(zip_path):
        raise SystemExit(f"上游插件zip不存在：{zip_path}")
    got = _sha256(zip_path)
    if got != expected_sha256:
        raise SystemExit(
            f"{os.path.basename(zip_path)} sha256不符："
            f"期望 {expected_sha256}，实际 {got}")
    if not str(version or "").strip():
        raise SystemExit("缺少主包版本，需通过--version指定")
    work = tempfile.mkdtemp(prefix="nopass-plugin-upstream-")
    try:
        unpacked = os.path.join(work, "unpacked")
        os.makedirs(unpacked)
        _safe_extract(zip_path, unpacked)
        plugin_json = os.path.join(unpacked, "plugin.json")
        if not os.path.isfile(plugin_json):
            raise SystemExit("上游zip根目录缺少plugin.json")
        try:
            with open(plugin_json, encoding="utf-8") as fh:
                manifest = json.load(fh)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"上游plugin.json无法解析：{exc}")
        actual_name = manifest.get("name") if isinstance(manifest, dict) else None
        if expected_name and actual_name != expected_name:
            raise SystemExit(
                f"上游插件名不符：期望 {expected_name}，实际 {actual_name}")
        deb = build_plugin_deb(
            unpacked, out_dir=out_dir, version=version,
            work_dir=os.environ.get("NOPASS_WORK_DIR") or "/var/tmp")
        expected_prefix = f"nopass-agent-plugin-{actual_name}_"
        if not os.path.basename(deb).startswith(expected_prefix):
            raise SystemExit(
                f"上游插件名不符合预期：{os.path.basename(deb)}")
        return deb
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_entry(entry, out_dir, version, cache_dir=None):
    """按单条清单记录下载/校验并构建插件deb。"""
    url = (
        f"https://github.com/{entry['repo']}/releases/download/"
        f"{urllib.parse.quote(entry['tag'], safe='')}/"
        f"{urllib.parse.quote(entry['asset'], safe='')}"
    )
    local = None
    if cache_dir:
        candidate = os.path.join(cache_dir, entry["asset"])
        if os.path.isfile(candidate):
            local = candidate
    if local:
        return build_from_zip(
            local, entry["sha256"], out_dir, version,
            expected_name=entry["name"])
    work = tempfile.mkdtemp(prefix="nopass-plugin-fetch-")
    try:
        zip_path = os.path.join(work, entry["asset"])
        _download(url, zip_path)
        return build_from_zip(
            zip_path, entry["sha256"], out_dir, version,
            expected_name=entry["name"])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_plugins_from_list(list_path, out_dir, version, cache_dir=None):
    """按清单逐项构建，任一插件失败则中止，返回全部deb路径。"""
    built = []
    for entry in load_plugins(list_path):
        try:
            built.append(build_entry(
                entry, out_dir, version, cache_dir=cache_dir))
        except SystemExit as exc:
            raise SystemExit(f"插件打包失败（{entry['name']}）：{exc}")
    return built