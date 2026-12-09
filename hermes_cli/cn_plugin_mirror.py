"""[CN-fork] P-110: serve catalog plugin installs from the plugin trees the CN runtime ships.

Upstream moved the Chinese IM platforms (Weixin, Feishu, QQ Bot, DingTalk, WeCom, Yuanbao) and the memory
providers out of core into catalog plugins that ``hermes_cli.left_core_migration`` and ``hermes plugins
install`` fetch from GitHub at the catalog's pinned commit. CN Desktop ships a frozen runtime to users who
often cannot reach GitHub, so the runtime carries those plugin trees (``cn_plugin_mirror/``, refreshed by
``scripts/cn_vendor_plugins.py``) and :func:`materialize` hands them to the installer in place of a clone.

Only an exact pinned commit is served, and only when the mirror holds that very commit of that repository
(``<mirror>/<owner>/<repo>/<sha>/``): a moved pin or an unpinned branch install still goes to the network,
so the mirror never installs code the catalog did not pin. Set ``HERMES_CN_PLUGIN_MIRROR`` to point at
another mirror root, or to ``off`` to disable the mirror.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SCP_RE = re.compile(r"^[\w.-]+@([\w.-]+):(.+)$")


def mirror_root() -> Optional[Path]:
    """The mirror directory, or ``None`` when disabled or absent."""
    configured = os.environ.get("HERMES_CN_PLUGIN_MIRROR", "").strip()
    if configured.lower() in {"off", "0", "false", "no"}:
        return None
    if configured:
        root = Path(configured)
    else:
        from hermes_cli._startup_fast import project_root_str

        base = Path(getattr(sys, "_MEIPASS", "") or project_root_str())
        root = base / "cn_plugin_mirror"
    return root if root.is_dir() else None


def repo_slug(git_url: str) -> Optional[tuple[str, str]]:
    """``(owner, repo)`` of a GitHub URL (https, ssh or scp form), else ``None``."""
    url = (git_url or "").strip()
    scp = _SCP_RE.match(url)
    if scp:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urlparse(url)
        host, path = parsed.hostname or "", parsed.path
    if host.lower() not in {"github.com", "www.github.com"}:
        return None
    parts = [p for p in path.strip("/").removesuffix(".git").split("/") if p]
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


def mirrored_tree(git_url: str, revision: Optional[str], subdir: Optional[str] = None) -> Optional[Path]:
    """The mirror tree for *git_url* at exactly *revision* (holding *subdir* when given), else ``None``."""
    root = mirror_root()
    slug = repo_slug(git_url)
    rev = (revision or "").strip().lower()
    if root is None or slug is None or not _SHA_RE.match(rev):
        return None
    # Directory names are compared case-insensitively so a case-insensitive filesystem and the catalog's
    # spelling of the owner/repo never disagree.
    tree = _child(_child(root, slug[0]), slug[1])
    tree = _child(tree, rev) if tree is not None else None
    if tree is None:
        return None
    if subdir:
        inner = (tree / subdir.strip("/")).resolve()
        if not inner.is_dir() or tree.resolve() not in inner.parents:
            return None
    return tree


def _child(parent: Optional[Path], name: str) -> Optional[Path]:
    if parent is None or not parent.is_dir():
        return None
    exact = parent / name
    if exact.is_dir():
        return exact
    lowered = name.lower()
    return next((p for p in parent.iterdir() if p.is_dir() and p.name.lower() == lowered), None)


def _frozen_runtime() -> bool:
    try:
        from tools.runtime_compat import is_frozen_runtime
    except Exception:  # pragma: no cover - runtime_compat is part of the CN runtime
        return bool(getattr(sys, "frozen", False))
    return is_frozen_runtime()


def materialize(dest: Path, git_url: str, revision: Optional[str], subdir: Optional[str] = None) -> Optional[str]:
    """Copy the mirrored tree for (*git_url*, *revision*) to *dest* the way a sparse clone would lay it out
    and return the commit sha, or ``None`` when the mirror does not hold it (the caller then clones).

    In the frozen runtime a plugin's ``pyproject.toml`` is left out: its dependencies are frozen into the
    runtime (``cn-desktop`` extra) and there is no environment to resolve them into, so the installer must
    treat it as a manifest-only plugin."""
    tree = mirrored_tree(git_url, revision, subdir)
    if tree is None:
        return None
    frozen = _frozen_runtime()
    skip = {"pyproject.toml", "uv.lock"} if frozen else set()
    try:
        shutil.copytree(tree, dest, ignore=(lambda _d, names: [n for n in names if n in skip]) if skip else None)
    except OSError:
        logger.warning("cn plugin mirror copy of %s failed; cloning instead", git_url, exc_info=True)
        shutil.rmtree(dest, ignore_errors=True)
        return None
    logger.info("installed %s%s at %s from the CN plugin mirror", git_url, f"#{subdir}" if subdir else "",
                revision[:12])
    return revision.strip().lower()
