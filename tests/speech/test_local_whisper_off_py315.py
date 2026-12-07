"""[CN-fork] D-0062: local Whisper is switched off on the CN Python 3.15 runtime."""

import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import speech.transcription.local as local
import speech.transcription.transcriber as transcriber

ROOT = Path(__file__).resolve().parents[2]


def test_switch_matches_the_faster_whisper_marker():
    assert local.LOCAL_WHISPER_INSTALLABLE == (sys.version_info < (3, 15))
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    pins = [dep for deps in extras.values() for dep in deps if dep.startswith("faster-whisper")]
    assert pins and all("python_version < '3.15'" in dep for dep in pins)


def test_no_lazy_install_attempt_when_off(monkeypatch):
    monkeypatch.setattr(local, "LOCAL_WHISPER_INSTALLABLE", False)
    with patch("pm.ensure_import", side_effect=AssertionError("must not install")) as ensure:
        assert local._try_lazy_install_stt() is False
    ensure.assert_not_called()


def test_transcribe_local_says_why_when_off(monkeypatch, tmp_path):
    monkeypatch.setattr(transcriber, "LOCAL_WHISPER_INSTALLABLE", False)
    monkeypatch.setattr(transcriber, "_HAS_FASTER_WHISPER", False)
    monkeypatch.setattr(transcriber, "_try_lazy_install_stt", lambda: False)
    result = transcriber._transcribe_local(str(tmp_path / "a.wav"), "base")
    assert result["success"] is False
    assert "faster-whisper not installed" in result["error"] and "Python 3.15" in result["error"]


def test_picker_row_installs_nothing_on_315():
    from hermes_cli.tools_config import TOOL_CATEGORIES
    row, = (r for r in TOOL_CATEGORIES["stt"]["providers"] if r["name"] == "Local Whisper")
    assert row.get("stt_provider") == "local"
    if sys.version_info >= (3, 15):
        assert not row.get("post_setup")
        assert "3.15" in row.get("tag", "")
    else:
        assert row.get("post_setup") == "faster_whisper"
