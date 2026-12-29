"""Dashboard media reads must not run on the event-loop thread."""

import threading
from pathlib import Path

import pytest

from hermes_cli.web_routers import files


@pytest.mark.asyncio
async def test_get_media_reads_and_encodes_off_event_loop(monkeypatch, tmp_path):
    """The bounded media payload is read from a worker thread."""
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    image = image_dir / "sample.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimage-data")

    monkeypatch.setattr(files, "get_hermes_home", lambda: tmp_path)
    original_open = Path.open
    read_threads = []

    def _tracking_open(path, *args, **kwargs):
        if path == image:
            read_threads.append(threading.current_thread())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _tracking_open)
    event_loop_thread = threading.current_thread()

    response = await files.get_media(str(image))

    assert response["data_url"].startswith("data:image/png;base64,")
    assert read_threads
    assert all(thread is not event_loop_thread for thread in read_threads)


@pytest.mark.asyncio
async def test_files_media_uses_the_selected_upload_home(monkeypatch, tmp_path):
    from fastapi import HTTPException

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    work = home / "profiles" / "work"
    image = work / "uploads" / "photo.png"
    image.parent.mkdir(parents=True)
    (work / "config.yaml").write_text("{}", encoding="utf-8")
    image.write_bytes(b"png")
    assert (await files.get_media(str(image), profile="work"))["data_url"] == "data:image/png;base64,cG5n"
    with pytest.raises(HTTPException) as denied:
        await files.get_media(str(image))
    assert denied.value.status_code == 403
