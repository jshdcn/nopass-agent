#!/usr/bin/env python3
"""按插件仓库发布的插件清单打包上游Agent Plugins zip为nopass插件deb。

本仓库不记录插件版本、不记录zip摘要，只记录一个来源指针
（packaging/plugins-source.json）：

  - repo：插件仓库owner/name
  - release：插件仓库发布插件清单的Release tag

插件仓库的build-plugins任务每轮构建全部插件，产出
.nopass-plugin/marketplace.json：插件集合、每个插件的version、zip文件名与sha256
（与.claude-plugin/marketplace.json同构，但条目指向Agent Plugins包），随zip一起
发布到滚动Release。本仓库打包时按这份清单决定打哪些插件、打哪个版本、校验哪个
摘要，不在本仓库写死。

打包流程：取清单 -> 逐项取zip（或从NOPASS_PLUGIN_CACHE_DIR读取同名缓存）
-> 校验sha256 -> 校验zip里plugin.json的name/version与清单一致 -> 安全解包
-> build_plugin_deb.py；deb版本使用主包版本（由调用方传入），不改写上游插件
自身的版本号。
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

UNDECLARED = "未声明"
MARKETPLACE_NAME = "nopass-marketplace.json"
MARKETPLACE_SCHEMA = "nopass-plugin-marketplace/1"
DEFAULT_RELEASE = "plugins-latest"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_source(path):
    """读取插件来源指针，返回 {repo, release, marketplace_url, asset_base}。"""
    if not os.path.isfile(path):
        raise SystemExit(f"插件来源指针不存在：{path}")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"插件来源指针无法解析：{path}：{exc}")
    if not isinstance(raw, dict):
        raise SystemExit(f"插件来源指针顶层必须是对象：{path}")
    repo = raw.get("repo")
    if not isinstance(repo, str) or not _REPO_RE.match(repo.strip()):
        raise SystemExit(f"插件来源指针的repo不合法：{repo!r}")
    release = raw.get("release") or DEFAULT_RELEASE
    if not isinstance(release, str) or not release.strip():
        raise SystemExit(f"插件来源指针的release不合法：{release!r}")
    repo = repo.strip()
    release = urllib.parse.quote(release.strip(), safe="")
    base = f"https://github.com/{repo}/releases/download/{release}/"
    return {
        "repo": repo,
        "release": release,
        "marketplace_url": base + MARKETPLACE_NAME,
        "asset_base": base,
    }


def _read_file(target, what, work_dir):
    """读取目标文件：可以是http(s) URL，也可以是本地路径。返回(内容字节, 所在地址前缀)。"""
    if os.path.isfile(target):
        with open(target, "rb") as fh:
            return fh.read(), os.path.dirname(os.path.abspath(target))
    scheme = urllib.parse.urlparse(target).scheme
    if scheme in ("http", "https"):
        dest = os.path.join(work_dir, os.path.basename(target))
        _download(target, dest)
        with open(dest, "rb") as fh:
            return fh.read(), target.rsplit("/", 1)[0] + "/"
    raise SystemExit(f"{what}既不是本地文件也不是URL：{target}")


def load_marketplace(target):
    """读取插件清单并校验每个插件条目，返回规范化后的条目列表与清单信息。"""
    work = tempfile.mkdtemp(prefix="nopass-plugin-manifest-")
    try:
        raw_bytes, base = _read_file(target, "插件清单", work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        market = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SystemExit(f"插件清单无法解析：{exc}")
    if not isinstance(market, dict):
        raise SystemExit("插件清单顶层必须是对象")
    if market.get("schema") != MARKETPLACE_SCHEMA:
        raise SystemExit(
            f"插件清单schema不符：期望 {MARKETPLACE_SCHEMA}，"
            f"实际 {market.get('schema')!r}")
    plugins = market.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise SystemExit("插件清单里没有任何插件")
    entries = []
    seen = set()
    for index, item in enumerate(plugins):
        if not isinstance(item, dict):
            raise SystemExit(f"插件清单第{index + 1}项不是对象")
        entry = {}
        for key in ("name", "version", "asset", "sha256"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"插件清单第{index + 1}项缺少{key}")
            entry[key] = value.strip()
        name = entry["name"]
        if not _NAME_RE.match(name):
            raise SystemExit(f"插件名不合法：{name!r}")
        if name in seen:
            raise SystemExit(f"插件清单重复插件名：{name}")
        seen.add(name)
        if not _VER_RE.match(entry["version"]):
            raise SystemExit(
                f"插件{name}的版本不是X.Y.Z：{entry['version']!r}")
        asset = entry["asset"]
        if os.path.basename(asset) != asset or asset in (".", ".."):
            raise SystemExit(f"插件资产名不合法：{asset!r}")
        if not _SHA_RE.match(entry["sha256"]):
            raise SystemExit(f"插件{name}的sha256格式不合法")
        entry["sha256"] = entry["sha256"].lower()
        entry["asset_base"] = base
        entries.append(entry)
    origin = {
        "marketplace": market.get("name") or UNDECLARED,
        "generated_at": market.get("generated_at") or UNDECLARED,
        "upstream_commit": (market.get("source") or {}).get("commit")
        or UNDECLARED,
    }
    return entries, origin


def _download(url, dest):
    req = urllib.request.Request(
        url, headers={"User-Agent": "nopass-agent-plugin-packager"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as fh:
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
                   expected_name=None, expected_version=None):
    """校验zip摘要 -> 安全解包 -> 构建插件deb，返回deb路径。"""
    deb, _ = _build_from_zip(
        zip_path, expected_sha256, out_dir, version,
        expected_name=expected_name, expected_version=expected_version)
    return deb


def _build_from_zip(zip_path, expected_sha256, out_dir, version,
                    expected_name=None, expected_version=None):
    """同build_from_zip，另外返回上游zip里plugin.json的内容。"""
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
        if not isinstance(manifest, dict):
            raise SystemExit("上游plugin.json顶层必须是对象")
        actual_name = manifest.get("name")
        if expected_name and actual_name != expected_name:
            raise SystemExit(
                f"上游插件名不符：期望 {expected_name}，实际 {actual_name}")
        actual_version = manifest.get("version")
        if not isinstance(actual_version, str) or not actual_version.strip():
            raise SystemExit("上游plugin.json缺少version")
        if expected_version and actual_version.strip() != expected_version:
            raise SystemExit(
                f"插件{actual_name}版本与市场清单不符："
                f"清单 {expected_version}，zip里 {actual_version.strip()}")
        deb = build_plugin_deb(
            unpacked, out_dir=out_dir, version=version,
            work_dir=os.environ.get("NOPASS_WORK_DIR") or "/var/tmp")
        expected_prefix = f"nopass-agent-plugin-{actual_name}_"
        if not os.path.basename(deb).startswith(expected_prefix):
            raise SystemExit(
                f"上游插件名不符合预期：{os.path.basename(deb)}")
        return deb, manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_entry(entry, out_dir, version, cache_dir=None):
    """按市场清单条目下载/校验并构建插件deb，返回产物与上游实产版本。"""
    asset_base = entry.get("asset_base") or ""
    url = asset_base + urllib.parse.quote(entry["asset"], safe="") \
        if asset_base else ""
    local = None
    if cache_dir:
        candidate = os.path.join(cache_dir, entry["asset"])
        if os.path.isfile(candidate):
            local = candidate
    if local:
        return _record(entry, local, out_dir, version)
    if not url:
        raise SystemExit(f"插件{entry['name']}没有可下载地址")
    work = tempfile.mkdtemp(prefix="nopass-plugin-fetch-")
    try:
        zip_path = os.path.join(work, entry["asset"])
        _download(url, zip_path)
        return _record(entry, zip_path, out_dir, version)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _record(entry, zip_path, out_dir, version):
    deb, manifest = _build_from_zip(
        zip_path, entry["sha256"], out_dir, version,
        expected_name=entry["name"], expected_version=entry["version"])
    return {
        "name": entry["name"],
        "version": str(manifest["version"]).strip(),
        "asset": entry["asset"],
        "source": entry.get("source") or "",
        "deb": os.path.basename(deb),
        "deb_sha256": _sha256(deb),
        "upstream_sha256": entry["sha256"],
    }


def build_plugins_from_marketplace(marketplace_target, out_dir, version,
                                   cache_dir=None, manifest_path=None,
                                   source=None):
    """按插件仓库的市场清单逐项构建，任一失败即整批中止。

    marketplace_target可以是URL或本地文件；source是来源指针（写进清单留档）。返回插件deb路径列表。任何一个插件打不出来就直接 SystemExit，
    不留“少一个插件”的产物：调用方（人工打包或发布流水线）必须先处理掉
    插件问题，主体与连接器包才可能继续构建。
    """
    entries, origin = load_marketplace(marketplace_target)
    built = []
    records = []
    for entry in entries:
        try:
            record = build_entry(
                entry, out_dir, version, cache_dir=cache_dir)
        except SystemExit as exc:
            raise SystemExit(
                f"插件打包失败（{entry['name']}）：{exc}；"
                "已中止，未构建主体与连接器包")
        records.append(record)
        built.append(os.path.join(out_dir, record["deb"]))
    if manifest_path:
        os.makedirs(os.path.dirname(os.path.abspath(manifest_path)),
                    exist_ok=True)
        source = source or {}
        payload = {
            "main_version": version,
            "marketplace": {
                "name": origin.get("marketplace") or UNDECLARED,
                "source": source.get("repo") or UNDECLARED,
                "release": source.get("release") or "本地/自定义清单",
                "generated_at": origin.get("generated_at") or UNDECLARED,
                "upstream_commit": origin.get("upstream_commit") or UNDECLARED,
            },
            "plugins": records,
        }
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        print(f"built: {manifest_path} ({len(records)} 个插件)")
    return built
