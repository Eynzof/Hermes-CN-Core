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


def update_refusal() -> Optional[str]:
    """Why this runtime does not update plugins on their own, or ``None`` when it may."""
    return UPDATE_REFUSED if getattr(sys, "frozen", False) else None
