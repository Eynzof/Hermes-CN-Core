"""Read the channel policy without loading adapters or writing profile files."""
from pathlib import Path

UNREADABLE = "无法读取渠道配置。新渠道已暂停启动，已连接的渠道沿用上次有效设置。请检查用户和管理员的 config.yaml，修复后重启网关。"
PARTIAL = "部分渠道配置格式有误。这些渠道已暂停启动，已连接的渠道沿用上次有效设置。请修复 config.yaml 后重启网关。"
RESTART = "渠道配置已可读取。请重启网关以启用之前暂停的渠道。"


def _read_user(home: Path):
    # [CN-fork] 9085490d66: the raw user layer for the channel policy (no defaults, no adapters),
    # through the config backend's raw reader so a non-file backend is honoured too.
    from hermes_cli.config_backend import read_config_doc
    return read_config_doc(home / "config.yaml")


def read_channel_layers(home: Path):
    from hermes_cli.managed_scope import apply_managed_overlay
    try:
        user = _read_user(home)
    except FileNotFoundError:
        if (home / "config.yaml").is_symlink():
            raise
        user = {}
    if user is None:  # empty YAML document
        user = {}
    if not isinstance(user, dict):
        raise ValueError("Channel config.yaml must contain a mapping")
    managed = apply_managed_overlay({}, strict=True)
    return user, managed


def partial_notice(names: set[str]) -> str:
    from gateway.config import Platform
    known = []
    for name in sorted(n for n in names if isinstance(n, str)):
        try:
            known.append(Platform(name).value)
        except ValueError:
            continue
    return f"{PARTIAL} 涉及渠道：{'、'.join(known)}。" if known else PARTIAL


def _valid_block(block, name=None) -> bool:
    from gateway.config import _BUILTIN_PLATFORM_VALUES, PlatformConfig
    if not isinstance(block, dict) or not isinstance(block.get("extra", {}), dict):
        return False
    if "enabled" in block and str(block["enabled"]).strip().lower() not in {
        "true", "false", "on", "off", "yes", "no", "1", "0",
    }:
        return False
    if any(block.get(key) is not None and not isinstance(block[key], str) for key in ("token", "api_key")):
        return False
    if name not in _BUILTIN_PLATFORM_VALUES:
        # v0.23.6: channels that left core (dingtalk, yuanbao, ...) are plugin platforms. Their nested
        # fields (a bare ``home_channel: {chat_id}``, what the plugin's home lookup reads) do not parse
        # as a core PlatformConfig, so a full parse would flag a healthy block. Decide by the built-in
        # set, not ``Platform(name)``: a plugin that registered once leaves a dynamic member behind.
        return True
    try:
        PlatformConfig.from_dict(block)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    return True


def invalid_channel_blocks(doc: dict) -> set[str]:
    """Inspect the supported platform locations before the adapter-specific bridges run."""
    from gateway.config import Platform
    gateway = doc.get("gateway", {})
    if gateway is None:
        gateway = {}
    if not isinstance(gateway, dict):
        raise ValueError("gateway must contain a mapping")
    bad = set()
    for section in (doc, gateway):
        platforms = section.get("platforms", {})
        if platforms is None:
            platforms = {}
        if not isinstance(platforms, dict):
            raise ValueError("platforms must contain a mapping")
        blocks = list(platforms.items())
        for name, block in section.items():
            try:
                Platform(name)
            except (ValueError, TypeError):
                continue
            blocks.append((name, block))
        for name, block in blocks:
            if not _valid_block(block, name):
                bad.add(name)
    return bad


def isolate_invalid_blocks(doc: dict, names: set[str]) -> None:
    """Suppress every spelling of a bad channel in this in-memory document only."""
    if not names:
        return
    for section in (doc, doc.get("gateway") or {}):
        for mapping in (section, section.get("platforms") or {}):
            for name in names.intersection(mapping):
                mapping[name] = {"enabled": False}
    if doc.get("platforms") is None:
        doc["platforms"] = {}
    for name in names:
        doc["platforms"][name] = {"enabled": False}


def _invalid_for_home(home: Path) -> set[str]:
    from hermes_cli.config import _deep_merge
    user, managed = read_channel_layers(home)
    return invalid_channel_blocks(_deep_merge(user, managed) if managed else user)


def channel_config_notice(home: Path, startup_notice: bool = False) -> str | None:
    try:
        bad = _invalid_for_home(home)
        if bad:
            return partial_notice(bad)
    except Exception:
        return UNREADABLE
    return RESTART if startup_notice else None


def channel_is_held(home: Path, name: str) -> bool:
    try:
        return name in _invalid_for_home(home)
    except Exception:
        return name not in {"api_server", "local"}
