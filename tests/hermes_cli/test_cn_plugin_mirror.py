"""[CN-fork] P-110: catalog installs are served from the shipped plugin mirror at the exact pin."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import cn_plugin_mirror as mirror

SHA = "d491bd91ef74d7e8791b1dda7d9600ca1a26add5"
URL = "https://github.com/NousResearch/hermes-official-plugins"


@pytest.fixture
def root(tmp_path, monkeypatch):
    tree = tmp_path / "mirror" / "NousResearch" / "hermes-official-plugins" / SHA / "weixin"
    tree.mkdir(parents=True)
    (tree / "plugin.yaml").write_text("name: weixin\n", encoding="utf-8")
    (tree / "__init__.py").write_text("", encoding="utf-8")
    (tree / "pyproject.toml").write_text("[project]\nname='hermes-weixin'\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CN_PLUGIN_MIRROR", str(tmp_path / "mirror"))
    monkeypatch.setattr(mirror, "_frozen_runtime", lambda: False)
    return tmp_path / "mirror"


@pytest.mark.parametrize("url", [URL, URL + ".git", "git@github.com:NousResearch/hermes-official-plugins.git",
                                 "https://github.com/nousresearch/Hermes-Official-Plugins"])
def test_url_forms_resolve(root, url):
    assert mirror.mirrored_tree(url, SHA, "weixin") is not None


def test_materialize_copies_sparse_layout(root, tmp_path):
    dest = tmp_path / "clone"
    assert mirror.materialize(dest, URL, SHA.upper(), "weixin") == SHA
    assert (dest / "weixin" / "plugin.yaml").is_file()
    assert (dest / "weixin" / "pyproject.toml").is_file()


def test_frozen_runtime_drops_pyproject(root, tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "_frozen_runtime", lambda: True)
    dest = tmp_path / "clone"
    assert mirror.materialize(dest, URL, SHA, "weixin") == SHA
    assert (dest / "weixin" / "plugin.yaml").is_file()
    assert not (dest / "weixin" / "pyproject.toml").exists()


@pytest.mark.parametrize("revision,subdir,url", [
    (None, "weixin", URL),                      # unpinned branch install goes to the network
    ("main", "weixin", URL),
    ("0" * 40, "weixin", URL),                  # a moved pin is not served stale
    (SHA, "feishu", URL),                       # subdir the mirror does not hold
    (SHA, "../../etc", URL),                    # no escaping the tree
    (SHA, "weixin", "https://gitlab.com/NousResearch/hermes-official-plugins"),
])
def test_not_served(root, tmp_path, revision, subdir, url):
    assert mirror.materialize(tmp_path / "clone", url, revision, subdir) is None
    assert not (tmp_path / "clone").exists()


def test_disabled(root, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_CN_PLUGIN_MIRROR", "off")
    assert mirror.materialize(tmp_path / "clone", URL, SHA, "weixin") is None


def test_clone_plugin_repo_uses_mirror_without_git(root, tmp_path, monkeypatch):
    from hermes_cli import plugins_cmd

    monkeypatch.setattr(plugins_cmd, "_resolve_git_executable", lambda: None)
    dest = tmp_path / "clone"
    assert plugins_cmd._clone_plugin_repo(dest, URL, SHA, "weixin") == SHA
    assert (dest / "weixin" / "__init__.py").is_file()


def test_shipped_mirror_matches_catalog_pins():
    """Every plugin MIRROR.yaml lists has a tree at the sha its catalog YAML pins (re-run the vendor script)."""
    import hermes_yaml as yaml

    repo = Path(__file__).resolve().parents[2]
    listed = yaml.safe_load((repo / "cn_plugin_mirror" / "MIRROR.yaml").read_text(encoding="utf-8"))["plugins"]
    for name in listed:
        entry = yaml.safe_load((repo / "plugin-catalog" / f"{name}.yaml").read_text(encoding="utf-8"))
        owner, repo_name = entry["repo"].rstrip("/").removesuffix(".git").split("/")[-2:]
        tree = repo / "cn_plugin_mirror" / owner / repo_name / entry["sha"]
        assert (tree / (entry.get("subdir") or "")).is_dir(), f"{name}: mirror missing for pin {entry['sha']}"
