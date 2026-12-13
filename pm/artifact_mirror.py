"""Public, content-addressed copies of reviewed binary inputs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from pm.downloader import Source
from pm.index_config import npm_registry, npm_registry_url

_LAYOUT = json.loads(Path(__file__).with_name("artifact-mirror.json").read_text(encoding="utf-8-sig"))
KEY_PREFIX = _LAYOUT["prefix"]
PUBLIC_PREFIX = _LAYOUT["origin"] + "/" + KEY_PREFIX


def object_key(sha256: str) -> str:
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise ValueError("A pinned input requires a full lowercase SHA256")
    return KEY_PREFIX + sha256


def mirror_url(sha256: str) -> str:
    object_key(sha256)
    return PUBLIC_PREFIX + sha256


# [CN-fork] Chromium's first download (Chrome for Testing via cdn.playwright.dev) is slow or blocked from
# mainland China. The same zips are tried first from npmmirror's chrome-for-testing mirror; the lockfile URL
# and the content-addressed copy stay as fallbacks, and every source is held to the same pinned sha256.
# HERMES_CHROMIUM_MIRROR names another mirror root; "off" (or "0"/"none") disables the rewrite.
_PLAYWRIGHT_CFT = "https://cdn.playwright.dev/builds/cft/"
_CN_CHROMIUM_MIRROR = "https://cdn.npmmirror.com/binaries/chrome-for-testing/"


def cn_chromium_mirror_url(url: str, env=os.environ) -> str:
    """The domestic mirror URL for a Chrome-for-Testing zip in the lockfile, or "" (not one, or disabled)."""
    if not url.startswith(_PLAYWRIGHT_CFT):
        return ""
    root = (env.get("HERMES_CHROMIUM_MIRROR") or _CN_CHROMIUM_MIRROR).strip()
    if root.lower() in ("off", "0", "none", "false"):
        return ""
    if not root.startswith("https://"):
        return ""  # a pinned input never travels over plain http
    return root.rstrip("/") + "/" + url[len(_PLAYWRIGHT_CFT):]


def is_cn_chromium_mirror(url: str) -> bool:
    """Whether *url* is a CN Chromium mirror rewrite (a bad body there falls back instead of failing)."""
    return bool(url) and not url.startswith(_PLAYWRIGHT_CFT) and url.endswith(".zip") and (
        url.startswith(_CN_CHROMIUM_MIRROR)
        or url.startswith((os.environ.get("HERMES_CHROMIUM_MIRROR") or "\0").strip().rstrip("/") + "/"))


def pinned_source(url: str, dest: Path, sha256: str) -> Source:
    archive = mirror_url(sha256)
    if domestic := cn_chromium_mirror_url(url):
        return Source(domestic, dest, sha256, fallbacks=(url, archive))
    # The lock records registry.npmjs.org; a user's npm mirror serves the same pinned bytes (#123132).
    mirrored = npm_registry_url(url, os.environ)
    # A LAN registry is often plain http (#150032). Only its rewritten URL may use it.
    registry = npm_registry(os.environ) if mirrored != url else ""
    return Source(mirrored, dest, sha256, fallbacks=() if mirrored == archive else (archive,),
                  http_mirror=registry if registry.startswith("http://") else "")
