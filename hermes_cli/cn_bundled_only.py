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


def update_refusal() -> Optional[str]:
    """Why this runtime does not update plugins on their own, or ``None`` when it may."""
    return UPDATE_REFUSED if getattr(sys, "frozen", False) else None
