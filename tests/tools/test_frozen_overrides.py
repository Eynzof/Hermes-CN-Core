"""Exercise the same provider selection hook that runs before frozen imports."""

import importlib
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from hermes_cli.doctor import _check_frozen_speech
from tools import frozen_speech

_HOOK = Path(__file__).resolve().parents[2] / "scripts/pyinstaller_hooks/runtime-components.py"


@pytest.fixture
def overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    with patch.dict(sys.modules):
        for name in tuple(sys.modules):
            if name.partition(".")[0] in {"edge_tts", "telegram"}:
                del sys.modules[name]
        yield tmp_path / "overrides" / "python"


def _package(root, name, body):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text(body, encoding="utf-8")
    (folder / "part.py").write_text(f"VALUE = {name!r}\n", encoding="utf-8")
    return folder


def test_runtime_hook_selects_only_the_two_packages(overrides, monkeypatch, capsys):
    isolated = "from importlib.util import find_spec\nassert find_spec('unrelated_override') is None\n"
    edge = _package(overrides, "edge_tts", isolated + "from .part import VALUE\n")
    tg = _package(overrides, "telegram", isolated + "from telegram.part import VALUE\n")
    (overrides / "unrelated_override.py").touch()

    original_path = sys.path.copy()
    original_finders = sys.meta_path.copy()
    runpy.run_path(str(_HOOK))
    assert sys.path == original_path
    assert sys.meta_path == original_finders
    for name in ("edge_tts", "telegram"):
        module = importlib.import_module(name)
        assert module.VALUE == name
        frozen_speech.load_override(name)
        assert sys.modules[name] is module
        assert frozen_speech.provider_location(name) == f"用户替换组件（{module.__file__}）"
    assert frozen_speech.override_folder() == edge
    assert frozen_speech.provider_location() == f"用户替换组件（{edge / '__init__.py'}）"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _check_frozen_speech(False)
    output = capsys.readouterr().out
    assert f"Edge 朗读：用户替换组件（{edge / '__init__.py'}）" in output
    assert f"Telegram 组件：用户替换组件（{tg / '__init__.py'}）" in output


@pytest.mark.parametrize("broken,other", [("edge_tts", "telegram"), ("telegram", "edge_tts")])
def test_broken_override_restores_package_and_keeps_other_provider(overrides, broken, other, caplog):
    _package(overrides, broken, "from .part import VALUE\nraise RuntimeError('bad init')\n")
    _package(overrides, other, "from .part import VALUE\n")
    previous = object()
    sys.modules[f"{broken}.previous"] = previous
    runpy.run_path(str(_HOOK))
    assert broken not in sys.modules
    assert f"{broken}.part" not in sys.modules
    assert sys.modules[f"{broken}.previous"] is previous
    assert sys.modules[other].VALUE == other
    assert "bad init" in caplog.text
    assert "随包版本" in caplog.text


def test_doctor_reports_bundled_components_only_in_frozen_runtime(overrides, monkeypatch, capsys):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    _check_frozen_speech(False)
    assert not capsys.readouterr().out
    monkeypatch.setattr(sys, "frozen", True)
    _check_frozen_speech(False)
    output = capsys.readouterr().out
    assert "Edge 朗读：随包组件" in output
    assert "Telegram 组件：随包组件" in output
    assert "telegram" not in sys.modules


def test_edge_api_loads_only_edge_and_preserves_preloaded_modules_on_failure(overrides, caplog):
    _package(overrides, "edge_tts", "from .part import VALUE\nraise RuntimeError('broken edge')\n")
    _package(overrides, "telegram", "raise AssertionError('unexpected telegram import')\n")
    original = object()
    sys.modules["edge_tts"] = original
    frozen_speech.load_override()
    assert "broken edge" in caplog.text
    assert sys.modules["edge_tts"] is original
    assert "edge_tts.part" not in sys.modules
    assert "telegram" not in sys.modules
    assert frozen_speech.provider_location() == "随包组件"
