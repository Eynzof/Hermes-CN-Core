"""[CN-fork] Chromium's first download tries the domestic Chrome-for-Testing mirror, held to the pinned hash."""
import hashlib

import pytest

from tests.pm._range_server import RangeHandler, url
from tests.pm._range_server import dl_server as dl_server  # noqa: PLC0414 -- pytest fixture re-export

_LOCK_URL = "https://cdn.playwright.dev/builds/cft/158.0.8127.88/mac-arm64/chrome-mac-arm64.zip"
_MIRROR_URL = "https://cdn.npmmirror.com/binaries/chrome-for-testing/158.0.8127.88/mac-arm64/chrome-mac-arm64.zip"


def test_chromium_lock_url_tries_the_domestic_mirror_first(tmp_path, monkeypatch):
    from pm.artifact_mirror import mirror_url, pinned_source

    monkeypatch.delenv("HERMES_CHROMIUM_MIRROR", raising=False)
    digest = "b" * 64
    source = pinned_source(_LOCK_URL, tmp_path / "chrome.zip", digest)
    assert source.url == _MIRROR_URL
    assert source.fallbacks == (_LOCK_URL, mirror_url(digest))
    assert source.sha256 == digest  # the mirror never skips the pinned hash


@pytest.mark.parametrize("value", ["off", "0", "none", "http://plain.example/cft"])
def test_mirror_can_be_turned_off_and_never_uses_plain_http(tmp_path, monkeypatch, value):
    from pm.artifact_mirror import pinned_source

    monkeypatch.setenv("HERMES_CHROMIUM_MIRROR", value)
    assert pinned_source(_LOCK_URL, tmp_path / "chrome.zip", "c" * 64).url == _LOCK_URL


def test_custom_mirror_root(tmp_path, monkeypatch):
    from pm.artifact_mirror import pinned_source

    monkeypatch.setenv("HERMES_CHROMIUM_MIRROR", "https://mirror.example/cft/")
    source = pinned_source(_LOCK_URL, tmp_path / "chrome.zip", "d" * 64)
    assert source.url == "https://mirror.example/cft/158.0.8127.88/mac-arm64/chrome-mac-arm64.zip"


def test_other_artifacts_are_untouched(tmp_path, monkeypatch):
    from pm.artifact_mirror import pinned_source

    monkeypatch.delenv("HERMES_CHROMIUM_MIRROR", raising=False)
    lock_url = "https://github.com/bitwarden/sdk-sm/releases/download/bws-v2.0.0/bws.zip"
    assert pinned_source(lock_url, tmp_path / "bws.zip", "e" * 64).url == lock_url


@pytest.mark.parametrize("mirror_body", ["tampered", "missing"])
def test_bad_or_missing_mirror_falls_back_to_the_lock_url(tmp_path, dl_server, monkeypatch, mirror_body):
    """Wrong bytes or a 404 on the mirror fall back; the lock URL's bytes are checked against the same pin."""
    from pm.downloader import Download, Source

    body = b"chrome for testing zip"
    digest = hashlib.sha256(body).hexdigest()
    mirror_root = url(dl_server, "/cn-cft")
    monkeypatch.setenv("HERMES_CHROMIUM_MIRROR", mirror_root)
    RangeHandler.payloads["/official/chrome.zip"] = body
    if mirror_body == "tampered":
        RangeHandler.payloads["/cn-cft/chrome.zip"] = b"not the pinned build!!"
    else:
        RangeHandler.payloads.pop("/cn-cft/chrome.zip", None)
    source = Source(mirror_root + "/chrome.zip", tmp_path / "chrome.zip", digest,
                    fallbacks=(url(dl_server, "/official/chrome.zip"),))
    assert Download([source], partials_dir=tmp_path / "partials").run() == [source.dest]
    assert source.dest.read_bytes() == body


def test_a_hash_mismatch_elsewhere_still_fails(tmp_path, dl_server, monkeypatch):
    from pm.downloader import Download, HashError, Source

    monkeypatch.delenv("HERMES_CHROMIUM_MIRROR", raising=False)
    RangeHandler.payloads["/some/tool.zip"] = b"tampered"
    RangeHandler.payloads["/fallback/tool.zip"] = b"pinned"
    source = Source(url(dl_server, "/some/tool.zip"), tmp_path / "tool.zip", hashlib.sha256(b"pinned").hexdigest(),
                    fallbacks=(url(dl_server, "/fallback/tool.zip"),))
    with pytest.raises(HashError):
        Download([source], partials_dir=tmp_path / "partials").run()
