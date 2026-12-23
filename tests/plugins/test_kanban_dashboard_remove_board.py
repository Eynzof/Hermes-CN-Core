"""[CN-fork] P-146: DELETE /boards/{slug} with the board's own event stream open, and with its folder in use."""
from __future__ import annotations

import errno
import importlib.util
from pathlib import Path
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_boards as kbb


@pytest.fixture
def api(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    kb.create_board("team")
    kb.set_current_board("team")
    path = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_plugin_api_remove_board", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_ws_upgrade_authorized", lambda _ws: True)
    app = FastAPI()
    app.include_router(module.router, prefix="/k")
    with TestClient(app) as client:
        yield module, client


def test_a_board_in_use_answers_409_with_the_reason(api, monkeypatch):
    _module, client = api
    monkeypatch.setattr(kbb, "_REMOVE_RETRY_DELAYS", (0.01,))

    def rename(self, _target):
        raise PermissionError(errno.EACCES, "Access is denied", str(self))
    monkeypatch.setattr(Path, "rename", rename)
    answer = client.delete("/k/boards/team")
    assert answer.status_code == 409
    assert "nothing was lost" in answer.json()["detail"]
    assert client.get("/k/boards").json()["current"] == "team"


def test_the_boards_own_event_stream_lets_go_of_it(api, monkeypatch):
    """The board being deleted is the one on screen, so its stream always has the database open."""
    module, client = api
    streams = []
    real_init = module._EventTail.__init__

    def init(self, board):
        real_init(self, board)
        streams.append(self)
    monkeypatch.setattr(module._EventTail, "__init__", init)
    real_rename = Path.rename

    def rename(self, target):  # as Windows: refused while the stream's connection is open
        if any(stream._conn is not None for stream in streams):
            raise PermissionError(errno.EACCES, "Access is denied", str(self))
        return real_rename(self, target)
    monkeypatch.setattr(Path, "rename", rename)

    with client.websocket_connect("/k/events?board=team") as ws:
        from tests.waiting import wait_until
        wait_until(lambda: streams and streams[0]._conn is not None, timeout=10, what="the stream to open the board")
        assert client.delete("/k/boards/team").status_code == 200
        closed = ws.receive()
    assert closed["type"] == "websocket.close" and closed["code"] == 1001
    assert not (kb.board_dir("team") / "kanban.db").exists()
