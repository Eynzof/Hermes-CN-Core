"""[CN-fork] P-122: the frozen runtime runs the plugins it ships and installs no others.

Publishing a plugin goes through PM's worker, which needs a Python interpreter and an environment of its own; a frozen
runtime has neither. Before this check an install cloned the plugin, resolved its packages, left about 110 MB in the
data directory and then failed with an English worker error. A source install is not affected: :func:`install_refusal`
and :func:`update_refusal` return ``None`` there.
"""

from __future__ import annotations

import re
import sys
from typing import Optional

INSTALL_REFUSED = "当前版本只支持预装插件，其他插件的安装会在后续版本开放。"
UPDATE_REFUSED = "当前版本只支持预装插件，它们随 Hermes 一起更新；单独更新插件会在后续版本开放。"
PACKAGES_REFUSED = "当前版本不支持安装额外的组件"
PACKAGES_REMEDY = "请使用随当前版本提供的功能，后续版本会开放安装"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _ships(name: str) -> bool:
    if not _NAME.fullmatch(name):
        return False
    from hermes_cli.plugin_identity import bundled_plugins_dir
    root = bundled_plugins_dir()
    return any((parent / name / "plugin.yaml").is_file() for parent in (root, root / "platforms", root / "memory"))


def install_refusal(identifier: str = "") -> Optional[str]:
    """Why this runtime does not install *identifier* (a catalog name or a source), or ``None`` when it may."""
    if not getattr(sys, "frozen", False):
        return None
    name = (identifier or "").strip()
    return f"插件 {name} 已随当前版本预装，不需要安装。" if _ships(name) else INSTALL_REFUSED


def save_selection(selection: dict) -> None:
    """Write an enable or disable to the home's config.yaml without PM's worker, which only adds the packages the
    selection needs: bundled plugins need none. Raises for a newly enabled plugin that does need some, and when
    another writer changed the selection meanwhile; config.yaml is then unchanged."""
    from pm.filesystem import durable_write_bytes
    from pm.package import InstallError
    from pm.publication import PluginSelection, SelectionChanged, candidate_members, read_bytes_or_none

    chosen = PluginSelection(selection)
    if set(chosen.members) - set(candidate_members()):
        raise InstallError("pm", PACKAGES_REFUSED, PACKAGES_REMEDY)
    if read_bytes_or_none(chosen.path) != chosen.previous:
        raise SelectionChanged("plugin configuration changed while it was being saved; retry")
    durable_write_bytes(chosen.path, chosen.proposed)


# [CN-fork] P-127: what a frozen runtime still installs itself, in process (no PM worker): pinned file downloads that
# need no Python environment. Chromium is the browser tool's engine; nothing else qualifies.
FROZEN_INSTALLABLE = frozenset({"chromium"})


def installs_in_process(name: str) -> bool:
    """True when this frozen runtime installs *name* itself instead of refusing it like P-122."""
    return bool(getattr(sys, "frozen", False)) and name in FROZEN_INSTALLABLE


def frozen_lazy_install_allowed(name: str) -> bool:
    """Whether a frozen runtime may fetch *name* on first use although ``lazy_installs_allowed()`` said no.

    The Desktop starts its dashboard with ``HERMES_DISABLE_LAZY_INSTALLS=1`` to keep pip-style dependency installs
    off the first-run path. A frozen runtime makes none of those (P-122 refuses them), so that bridge variable does
    not hold back the downloads :data:`FROZEN_INSTALLABLE` names. The user's ``security.allow_lazy_installs`` still
    does, and an unreadable config fails closed like ``lazy_installs_allowed()``.
    """
    if not installs_in_process(name):
        return False
    try:
        from hermes_cli.config import cfg_get, load_config_readonly, require_readable_config_before_write

        require_readable_config_before_write()
        return cfg_get(load_config_readonly(), "security", "allow_lazy_installs", default=True) is True
    except Exception:
        return False


def frozen_chromium_hint() -> str:
    """What a frozen runtime tells the user when no Chromium is on disk after the one automatic attempt."""
    if frozen_lazy_install_allowed("chromium"):
        return ("浏览器需要的 Chromium 还没装好，自动下载没有成功。请检查网络后重试，或运行 `hermes pm install chromium`；"
                "也可以在 browser.executable_path 填写本机 Chrome 的路径。")
    return ("浏览器需要的 Chromium 还没安装，自动安装已在设置中关闭（security.allow_lazy_installs）。"
            "可以运行 `hermes pm install chromium` 安装，或在 browser.executable_path 填写本机 Chrome 的路径。")


def update_refusal() -> Optional[str]:
    """Why this runtime does not update plugins on their own, or ``None`` when it may."""
    return UPDATE_REFUSED if getattr(sys, "frozen", False) else None
