"""配置加载：默认值 < env 文件 < 进程环境；profile 文件覆盖全局配置。"""
import fcntl
import hashlib
import os
import re
from contextlib import contextmanager
import logx

DEFAULTS = {
    "FEISHU_APP_ID": "",
    "FEISHU_APP_SECRET": "",
    "AI_NAME": "",
    "AI_BASE_URL": "",
    "AI_API_KEY": "",
    "AI_MODEL": "",
    "AI_TIMEOUT": "25",
    # 429 等限流的短退避秒数
    "AI_RETRY_DELAY": "3",
    # 备选模型链：JSON 数组，每项 {"base_url","model","api_key"}，按顺序尝试；当前只读前 2 项
    "AI_FALLBACKS": "",
    # /update 通道：release=GitHub Release 已构建包；develop=main 分支源码编译
    "UPDATE_CHANNEL": "release",
    # 是否开放 /sys 等执行类命令；按 profile 配置，默认关闭
    "AGENT_ALLOW_SHELL": "false",
    # 当前 profile 可用的模型工具列表（逗号/空格分隔）；默认空=不开放
    "AGENT_TOOLS": "",
    # 当前 profile 可见的插件名列表（逗号/空格分隔）；默认空=不启用任何插件，* 表示全部
    "AGENT_PLUGINS": "",
    # 允许在首次关注/首条消息时自动创建专属 profile 的渠道（逗号/空格分隔）；默认空=关闭
    "PROFILE_AUTO_CREATE": "",
    # 自动创建 profile 时复制的模板文件；模板缺失或为空则不创建
    "PROFILE_TEMPLATE_PATH": "/etc/nopass-agent/profile.template.env",
}

PROFILE_MAP_PATH = "/etc/nopass-agent/profiles.map"
PROFILES_DIR = "/etc/nopass-agent/profiles"

# 这些配置属于 profile 私有，不从全局 /etc/nopass-agent/env 继承：
# - 模型配置与各类 API key：每个 profile 各配各的；
# - AGENT_TOOLS、AGENT_ALLOW_SHELL：按用户授权项，不能共用全局默认。
# 系统提示词不设配置项，由代码按 profile 的工具/执行权限分段自动生成。
# 其余（渠道凭据、监听/进程配置、超时/重试等非敏感项）可放全局 env 共享，
# profile 需要时仍可在自己的 env 里覆盖。
PROFILE_ONLY_KEYS = frozenset({
    "AI_BASE_URL",
    "AI_MODEL",
    "AI_API_KEY",
    "AI_FALLBACKS",
    "AGENT_ALLOW_SHELL",
    "AGENT_TOOLS",
    "AGENT_PLUGINS",
})


def _read_env_file(path):
    values = {}
    try:
        fh = open(path, "r", encoding="utf-8")
    except OSError:
        return values
    with fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config(env_path=None):
    """读全局配置：DEFAULTS < env 文件 < 当前进程环境。"""
    env_path = env_path or "/etc/nopass-agent/env"
    if not os.path.exists(env_path):
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    file_values = _read_env_file(env_path)
    cfg = dict(DEFAULTS)
    for key in cfg:
        if key in os.environ:
            cfg[key] = os.environ[key]
        elif key in file_values:
            cfg[key] = file_values[key]
    return cfg


CHANNEL_ALIASES = {
    "feishu": "feishu", "飞书": "feishu",
    "dingtalk": "dingtalk", "钉钉": "dingtalk",
    "wecom": "wecom", "企业微信": "wecom",
    "wechat-service": "wechat-service", "wechat": "wechat-service",
    "微信服务号": "wechat-service", "服务号": "wechat-service",
}


def _channel_key(name):
    raw = (name or "").strip()
    return CHANNEL_ALIASES.get(raw.lower(), CHANNEL_ALIASES.get(raw, raw))


def resolve_profile(channel, bot_id, uid, map_path=None):
    """(channel, bot_id, uid) -> profile 名；未命中返回空串。

    映射表每行四列：channel bot_id uid profile；# 开头为注释。
    channel 取 feishu / dingtalk / wecom / wechat-service
    （也认 飞书 / 钉钉 / 企业微信 / 微信服务号 / wechat）。
    空 channel / bot_id / uid 直接返回空，平台测试或探活流量不会落到任何 profile。
    """
    channel = _channel_key(channel)
    bot_id = (bot_id or "").strip()
    uid = (uid or "").strip()
    if not (channel and bot_id and uid):
        return ""
    path = map_path or PROFILE_MAP_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) < 4:
                    continue
                if (_channel_key(parts[0]) == channel
                        and parts[1] == bot_id and parts[2] == uid):
                    return parts[3]
    except OSError:
        return ""
    return ""


def load_profile_config(profile, env_path=None, profiles_dir=None):
    """全局共享配置 + 当前 profile 私有配置。

    全局 env 提供渠道、监听、超时等共享项；模型配置、API key、系统提示词、
    工具列表与命令授权是 profile 私有，先清掉全局/进程环境里的同名项，
    再叠加 profiles/<profile>.env。profile 仍可覆盖全局其它非敏感项。
    """
    cfg = load_config(env_path)
    for key in PROFILE_ONLY_KEYS:
        if key in cfg:
            cfg[key] = DEFAULTS.get(key, "")
    if profile:
        path = os.path.join(profiles_dir or PROFILES_DIR, f"{profile}.env")
        cfg.update(_read_env_file(path))
        cfg["NOPASS_PROFILE"] = profile
    return cfg


def resolve_profile_config(channel, bot_id, uid, map_path=None, env_path=None,
                           profiles_dir=None):
    """一次解析出 (profile, cfg)；未命中返回 ("", {})。"""
    profile = resolve_profile(channel, bot_id, uid, map_path=map_path)
    if not profile:
        return "", {}
    return profile, load_profile_config(
        profile, env_path=env_path, profiles_dir=profiles_dir)


def profile_allows_shell(cfg):
    return str((cfg or {}).get("AGENT_ALLOW_SHELL") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def auto_profile_channels(cfg=None):
    """允许自动建 profile 的渠道集合（来自全局配置 PROFILE_AUTO_CREATE）。"""
    raw = (cfg if cfg is not None else load_config()).get("PROFILE_AUTO_CREATE") or ""
    return {_channel_key(x) for x in re.split(r"[,\s]+", raw) if x.strip()}


def auto_profile_id(channel, bot_id, uid):
    """(channel, bot_id, uid) -> 自动创建的 profile 名。

    取三元组哈希而不是原始 uid：结果只含 [a-z0-9-]，没有路径分隔符，
    也不把用户标识写进文件名；同一三元组永远得到同一个名字，重复创建幂等。
    """
    raw = f"{_channel_key(channel)}\x00{(bot_id or '').strip()}\x00{(uid or '').strip()}"
    return "auto-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@contextmanager
def _profiles_locked(profiles_dir):
    """profiles 目录级互斥：并发首条消息时只让一个创建/删除生效。"""
    os.makedirs(profiles_dir, exist_ok=True)
    fd = open(os.path.join(profiles_dir, ".lock"), "a+")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        finally:
            fd.close()


def _merge_agent_tools(raw):
    """自动创建的 profile 默认启用长期记忆：把 memory 追加进 AGENT_TOOLS。"""
    names = [p for p in str(raw or "").replace(",", " ").split() if p]
    if not any(p.lower() == "memory" for p in names):
        names.append("memory")
    return ",".join(names)


def _auto_profile_env(body):
    """自动创建的 profile：强制关闭 shell，默认启用长期记忆。

    AGENT_ALLOW_SHELL 一律写成 false（模板写 true 也覆盖）；AGENT_TOOLS 在模板
    原有工具基础上补 memory（已有则不重复）。管理员手工创建的 profile 不走这里，
    是否启用 memory 由管理员在自己的 profile env 里决定。
    """
    out = []
    shell_seen = False
    tools_seen = False
    for raw in (body or "").splitlines():
        key, sep, val = raw.partition("=")
        if not sep or raw.lstrip().startswith("#"):
            out.append(raw)
            continue
        key = key.strip()
        if key == "AGENT_ALLOW_SHELL":
            out.append("AGENT_ALLOW_SHELL=false")
            shell_seen = True
        elif key == "AGENT_TOOLS":
            out.append("AGENT_TOOLS=" + _merge_agent_tools(val))
            tools_seen = True
        else:
            out.append(raw)
    if not shell_seen:
        out.append("AGENT_ALLOW_SHELL=false")
    if not tools_seen:
        out.append("AGENT_TOOLS=memory")
    return "\n".join(out) + "\n"


def ensure_profile(channel, bot_id, uid, map_path=None, profiles_dir=None,
                   template_path=None, channels=None):
    """查映射；未命中且该渠道开了自动创建时，按模板新建一个专属 profile。

    返回 profile 名；未命中且不允许/无法创建时返回空串。
    只新建不覆盖：已有映射或已有 profile 文件一律复用。
    """
    channel = _channel_key(channel)
    bot_id = (bot_id or "").strip()
    uid = (uid or "").strip()
    if not (channel and bot_id and uid):
        return ""
    map_path = map_path or PROFILE_MAP_PATH
    profiles_dir = profiles_dir or PROFILES_DIR
    existing = resolve_profile(channel, bot_id, uid, map_path=map_path)
    if existing:
        return existing
    allowed = (auto_profile_channels() if channels is None
               else {_channel_key(c) for c in channels})
    if channel not in allowed:
        return ""
    template = template_path or (load_config().get("PROFILE_TEMPLATE_PATH") or "")
    try:
        with open(template, "r", encoding="utf-8") as fh:
            body = fh.read()
    except OSError:
        logx.log_event("config_profile_auto_create", channel=channel, result="failed", reason="template_unreadable",
                       level="warning",
                       message=f"[配置] 自动创建 profile 跳过：模板不可读 {template}")
        return ""
    if not body.strip():
        logx.log_event("config_profile_auto_create", channel=channel, result="failed", reason="template_empty",
                       level="warning",
                       message=f"[配置] 自动创建 profile 跳过：模板为空 {template}")
        return ""
    pid = auto_profile_id(channel, bot_id, uid)
    env_body = _auto_profile_env(body)
    try:
        with _profiles_locked(profiles_dir):
            existing = resolve_profile(channel, bot_id, uid, map_path=map_path)
            if existing:
                return existing
            env_path = os.path.join(profiles_dir, f"{pid}.env")
            if not os.path.exists(env_path):
                tmp = f"{env_path}.tmp.{os.getpid()}"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(env_body)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, env_path)
            # 先落 profile 文件再追加映射行，保证映射可见时 profile 已可用
            with open(map_path, "a", encoding="utf-8") as fh:
                fh.write(f"{channel} {bot_id} {uid} {pid}\n")
                fh.flush()
                os.fsync(fh.fileno())
    except OSError as exc:
        logx.log_event("config_profile_auto_create", channel=channel, result="failed", reason="write_failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                       message=f"[配置] 自动创建 profile 失败（profiles 目录 / profiles.map 不可写？）: {exc}")
        return ""
    logx.log_event("config_profile_auto_create", channel=channel, result="created", profile=pid,
                   message=f"[配置] 已自动创建 profile={pid} channel={channel}")
    return pid


def delete_profile(channel, bot_id, uid, map_path=None, profiles_dir=None):
    """删除 (channel, bot_id, uid) 的映射行；自动创建的 profile 连 env 文件一并删。

    返回被移除的 profile 名列表（可能为空）。手工映射到既有 profile（如 hand）的
    用户只删映射，不删共用的 profile 文件。写入失败（权限不足）时不抛异常，记日志返回 []。
    """
    channel = _channel_key(channel)
    bot_id = (bot_id or "").strip()
    uid = (uid or "").strip()
    if not (channel and bot_id and uid):
        return []
    map_path = map_path or PROFILE_MAP_PATH
    profiles_dir = profiles_dir or PROFILES_DIR
    removed = []
    try:
        with _profiles_locked(profiles_dir):
            try:
                with open(map_path, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()
            except OSError:
                lines = []
            kept = []
            for line in lines:
                parts = line.split("#", 1)[0].split()
                if (len(parts) >= 4 and _channel_key(parts[0]) == channel
                        and parts[1] == bot_id and parts[2] == uid):
                    removed.append(parts[3])
                    continue
                kept.append(line)
            if removed:
                tmp = f"{map_path}.tmp.{os.getpid()}"
                try:
                    with open(tmp, "w", encoding="utf-8") as fh:
                        fh.writelines(kept)
                        fh.flush()
                        os.fsync(fh.fileno())
                    try:
                        os.chmod(tmp, os.stat(map_path).st_mode & 0o7777)
                    except OSError:
                        pass
                    os.replace(tmp, map_path)
                except OSError:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    # 目录不可写（建不了临时文件/rename）时退回就地重写，只需 map 文件本身可写
                    with open(map_path, "w", encoding="utf-8") as fh:
                        fh.writelines(kept)
                        fh.flush()
                        os.fsync(fh.fileno())
    except OSError as exc:
        logx.log_event("config_profile_delete", channel=channel, stage="map", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                       message=f"[配置] 删除 profile 失败（profiles 目录 / profiles.map 不可写？）: {exc}")
        return []
    env_path = os.path.join(profiles_dir, f"{auto_profile_id(channel, bot_id, uid)}.env")
    if os.path.exists(env_path):
        try:
            os.remove(env_path)
        except OSError as exc:
            logx.log_event("config_profile_delete", channel=channel, stage="file", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                           message=f"[配置] 删除 profile 文件失败: {exc}")
    return removed
