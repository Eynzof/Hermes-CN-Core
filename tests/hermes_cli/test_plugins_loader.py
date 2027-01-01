import threading
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_cli import plugins_loader


def test_cold_profiles_keep_the_first_published_namespace(tmp_path, monkeypatch):
    from hermes_cli.plugins import PluginManager, PluginManifest

    modules = {}
    monkeypatch.setattr(plugins_loader, "sys", types.SimpleNamespace(modules=modules))
    creating, published = threading.Event(), threading.Event()

    def new_namespace(name):
        if not creating.is_set():
            creating.set()
            assert published.wait(15)
        return types.ModuleType(name)

    monkeypatch.setattr(plugins_loader, "types", types.SimpleNamespace(ModuleType=new_namespace))
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    manifest = PluginManifest(name="tool", path=str(tmp_path))

    def load(profile):
        manager = PluginManager(scope_key=str(tmp_path / profile))
        manager._load_directory_module(manifest, module_name=f"hermes_plugins.{profile}")
        return modules["hermes_plugins"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(load, "alpha")
        try:
            assert creating.wait(15)
            namespace = load("beta")
        finally:
            published.set()
        assert first.result(timeout=15) is namespace


def test_nested_plugin_load_runs_inline_on_deadline_worker(monkeypatch):
    monkeypatch.setattr(plugins_loader, "_resolve_plugin_load_timeout", lambda: 0.3)
    abandoned = []

    class Context:
        def __init__(self, name):
            self.name = name

        def _abandon_load(self):
            abandoned.append(self.name)

    observed_threads = []
    release = threading.Event()

    def outer_load():
        observed_threads.append(threading.current_thread())
        plugins_loader.run_with_load_deadline(
            "done", Context("done"), lambda: observed_threads.append(threading.current_thread()),
        )
        plugins_loader.run_with_load_deadline("hung", Context("hung"), release.wait)

    with pytest.raises(plugins_loader.PluginLoadTimeout):
        plugins_loader.run_with_load_deadline("outer", Context("outer"), outer_load)
    release.set()

    assert len(observed_threads) == 2
    assert observed_threads[0] is observed_threads[1]
    # The outer timeout abandons only contexts still loading, not a nested load that already finished.
    assert abandoned == ["outer", "hung"]
