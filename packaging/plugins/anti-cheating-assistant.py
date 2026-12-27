#!/usr/bin/env python3
"""anti-cheating-assistant插件打包配方：上游Release zip -> nopass插件deb。

本仓库只保存打包脚本和上游来源锁定，不保存插件文件：
  - 上游仓库：jshdcn/anti-cheating-assistant
  - 锁定版本：v1.0.0
  - 上游资产：anti-cheating-assistant-agent-plugins-1.0.0.zip
  - 资产sha256：0fbfc539c06f042cc247922b4b2b5c0db940c21f1c7aa60ee547e40636b49785
打包时下载并校验sha256，安全解包后调用build_plugin_deb.py；
deb版本使用主包版本（由build_debs.py通过--version传入），不改写插件里的版本。
"""
import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGING_DIR = os.path.dirname(HERE)
if PACKAGING_DIR not in sys.path:
    sys.path.insert(0, PACKAGING_DIR)

from build_plugin_deb import build_plugin_deb  # noqa: E402

UPSTREAM_REPO = "jshdcn/anti-cheating-assistant"
UPSTREAM_TAG = "v1.0.0"
UPSTREAM_ASSET = "anti-cheating-assistant-agent-plugins-1.0.0.zip"
UPSTREAM_URL = (
    f"https://github.com/{UPSTREAM_REPO}/releases/download/"
    f"{UPSTREAM_TAG}/{UPSTREAM_ASSET}"
)
UPSTREAM_SHA256 = (
    "0fbfc539c06f042cc247922b4b2b5c0db940c21f1c7aa60ee547e40636b49785"
)
PLUGIN_NAME = "anti-cheating-assistant"


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


def build_from_zip(zip_path, expected_sha256, out_dir, version):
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
        deb = build_plugin_deb(
            unpacked, out_dir=out_dir, version=version,
            work_dir=os.environ.get("NOPASS_WORK_DIR") or "/var/tmp")
        expected_prefix = f"nopass-agent-plugin-{PLUGIN_NAME}_"
        if not os.path.basename(deb).startswith(expected_prefix):
            raise SystemExit(
                f"上游插件名不符合预期：{os.path.basename(deb)}")
        return deb
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="打包anti-cheating-assistant插件deb")
    parser.add_argument("--out", default=os.environ.get("NOPASS_OUT", "/tmp"),
                        help="deb输出目录")
    parser.add_argument("--version", default=os.environ.get(
        "NOPASS_PLUGIN_VERSION", ""), help="deb版本，应与主包版本一致")
    args = parser.parse_args(argv)
    work = tempfile.mkdtemp(prefix="nopass-plugin-fetch-")
    try:
        local = os.environ.get("NOPASS_PLUGIN_ZIP", "").strip()
        if local:
            zip_path = local
        else:
            zip_path = os.path.join(work, UPSTREAM_ASSET)
            _download(UPSTREAM_URL, zip_path)
        deb = build_from_zip(
            zip_path, UPSTREAM_SHA256, args.out, args.version)
        print(f"built: {deb}")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
