"""Guards for install.sh self-contained layout support ([CN-fork] 7df43dbba7)."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"


def test_install_script_supports_isolated_dir_layout() -> None:
    text = INSTALL_SH.read_text()

    assert "--isolated-dir" in text
    assert "ISOLATED_LAYOUT=true" in text
    assert 'INSTALL_DIR="${INSTALL_DIR:-$HERMES_HOME/hermes-agent}"' in text
    assert "export HERMES_HOME" in text


def test_isolated_layout_keeps_common_caches_under_hermes_home() -> None:
    # Chromium is installed by pm into its own store under HERMES_HOME (v0.23.6), so the
    # installer no longer exports PLAYWRIGHT_BROWSERS_PATH.
    text = INSTALL_SH.read_text()

    assert 'export UV_CACHE_DIR="${UV_CACHE_DIR:-$HERMES_HOME/cache/uv}"' in text
    assert 'export PIP_CACHE_DIR="${PIP_CACHE_DIR:-$HERMES_HOME/cache/pip}"' in text
    assert 'export npm_config_cache="${npm_config_cache:-$HERMES_HOME/cache/npm}"' in text


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is POSIX-only")
def test_isolated_dir_clones_inside_the_isolated_root(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "git.log"
    (fake_bin / "git").write_text(
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
[ "$1" = "--version" ] && {{ echo "git version 2.50.0"; exit 0; }}
if [ "$1" = "clone" ]; then
  for arg in "$@"; do dest="$arg"; done
  mkdir -p "$dest/.git"; exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    (fake_bin / "git").chmod(0o755)
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", HOME=str(tmp_path))
    env.pop("HERMES_HOME", None)
    env.pop("HERMES_INSTALL_DIR", None)
    env["HERMES_INSTALL_CHANNEL"] = "main"
    result = subprocess.run(
        ["bash", str(INSTALL_SH), "--stage", "repository", "--isolated-dir", "iso"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "iso" / "hermes-agent" / ".git").is_dir()
    assert not (tmp_path / ".hermes").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is POSIX-only")
def test_isolated_dir_rerun_keeps_the_pre_0236_layout(tmp_path: Path) -> None:
    """An install made by the old fork (checkout at PATH, data in PATH/data) is updated in place."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "git.log"
    (fake_bin / "git").write_text(
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
[ "$1" = "--version" ] && {{ echo "git version 2.50.0"; exit 0; }}
[ "$1" = "clone" ] && exit 1
exit 0
""",
        encoding="utf-8",
    )
    (fake_bin / "git").chmod(0o755)
    old = tmp_path / "iso"
    (old / ".git").mkdir(parents=True)
    (old / "data").mkdir()
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", HOME=str(tmp_path))
    env.pop("HERMES_HOME", None)
    env.pop("HERMES_INSTALL_DIR", None)
    env["HERMES_INSTALL_CHANNEL"] = "main"
    subprocess.run(
        ["bash", str(INSTALL_SH), "--stage", "repository", "--isolated-dir", "iso"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert not (old / "hermes-agent").exists()
    assert not (old / "logs").exists()
    calls = log.read_text(encoding="utf-8")
    assert f"-C {old}" in calls and "clone" not in calls
