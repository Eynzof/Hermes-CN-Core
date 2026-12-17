"""Regression for #96: RTK is an optional PM package (`hermes pm install rtk`).
It is not in the default install, publishes 5 target assets, and every locked
artifact URL is what ``fetch_url`` builds."""

from __future__ import annotations

import re

from pm.defaults import default_packages
from pm.lock import Lockfile
from pm.paths import lockfile_path
from pm.registry import get_package

_RTK_TARGETS = ("win32-x64", "darwin-x64", "darwin-arm64", "linux-x64", "linux-arm64")


def test_every_locked_rtk_artifact_is_the_url_fetch_url_builds():
    lockfile = Lockfile(lockfile_path())
    package = get_package("rtk")
    version = lockfile.version("rtk")
    assert version
    locked = {target: [row["url"] for row in lockfile.artifacts("rtk", target)]
              for target in lockfile.pinned_artifacts("rtk")}
    assert set(locked) == set(_RTK_TARGETS)
    for target, urls in locked.items():
        assert urls == package.fetch_urls(version, target), target


def test_rtk_declares_gaps_for_unpublished_targets():
    package = get_package("rtk")
    assert package.missing_reason("win32-arm64")
    assert package.missing_reason("win32-x64") is None


def test_rtk_is_not_a_default_install_package():
    lockfile = Lockfile(lockfile_path())
    assert "rtk" in lockfile.names()
    assert "rtk" not in default_packages(
        lockfile.names(), target="linux-x64", declined_names=frozenset())


def test_rtk_locked_artifacts_carry_valid_sha256():
    lockfile = Lockfile(lockfile_path())
    for target in _RTK_TARGETS:
        for row in lockfile.artifacts("rtk", target):
            assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"]), (target, row)