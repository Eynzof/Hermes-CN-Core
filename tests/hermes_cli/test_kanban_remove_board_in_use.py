"""[CN-fork] P-146: removing a board whose folder is in use (Windows) changes nothing and says so.

The rename failure is what Windows raises for a directory holding an open file (WinError 5/32, both
``PermissionError``); the ``platforms("windows")`` tests take it from the real system.
"""
from __future__ import annotations

import errno
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_boards as kbb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbb, "_REMOVE_RETRY_DELAYS", (0.01, 0.01, 0.01))
    kb.init_db()
    kb.create_board("team", name="Team")
    with kbc.connect_closing(board="team") as conn:
        kb.create_task(conn, title="keep me", assignee="dev")
    kb.set_current_board("team")
    return "team"


def _in_use(monkeypatch, times):
    """The board's folder refuses to move *times* times. Returns the attempts made."""
    attempts = []
    real = Path.rename

    def rename(self, target):
        if self == kb.board_dir("team"):
            attempts.append(kb.board_being_removed("team"))
            if len(attempts) <= times:
                raise PermissionError(errno.EACCES, "Access is denied", str(self))
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    return attempts


def _titles():
    with kbc.connect_closing(board="team") as conn:
        return [r[0] for r in conn.execute("SELECT title FROM tasks")]


@pytest.mark.parametrize("archive", [True, False])
def test_a_board_in_use_is_left_exactly_as_it_was(board, monkeypatch, archive):
    attempts = _in_use(monkeypatch, times=99)
    with pytest.raises(kb.BoardBusyError, match="nothing was lost"):
        kb.remove_board(board, archive=archive)
    assert attempts == [True] * 4  # bounded, and announced to this process's own streams
    assert not kb.board_being_removed(board)
    assert kb.get_current_board() == board
    assert not kb.read_board_metadata(board).get("archived")
    assert _titles() == ["keep me"]


@pytest.mark.parametrize("archive", [True, False])
def test_a_brief_holder_is_waited_out(board, monkeypatch, archive):
    _in_use(monkeypatch, times=2)
    result = kb.remove_board(board, archive=archive)
    assert result["action"] == ("archived" if archive else "deleted")
    assert kb.get_current_board() == kb.DEFAULT_BOARD
    assert "team" not in [b["slug"] for b in kb.list_boards(include_archived=False)]
    left = list((kb.boards_root() / "_archived").iterdir())
    assert left == ([Path(result["new_path"])] if archive else [])


@pytest.mark.parametrize("archive", [True, False])
def test_a_board_picked_during_the_wait_stays_picked(board, monkeypatch, archive):
    """The user moves on to another board while the removal is being retried."""
    kb.create_board("next")
    real = Path.rename
    attempts = []

    def rename(self, target):
        if self == kb.board_dir("team"):
            attempts.append(1)
            if len(attempts) == 1:
                kb.set_current_board("next")
                raise PermissionError(errno.EACCES, "Access is denied", str(self))
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    kb.remove_board(board, archive=archive)
    assert kb.get_current_board() == "next"


def test_the_cli_reports_a_board_in_use(board, monkeypatch, capsys):
    from argparse import Namespace
    from hermes_cli import kanban_boards
    _in_use(monkeypatch, times=99)
    assert kanban_boards._cmd_boards_rm(Namespace(slug=board, delete=False, boards_action="rm")) != 0
    assert "nothing was lost" in capsys.readouterr().err


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("archive", [True, False])
def test_windows_an_open_connection_blocks_the_removal_until_it_closes(board, archive):
    with kbc.connect_closing(board=board) as conn:
        conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        with pytest.raises(kb.BoardBusyError):
            kb.remove_board(board, archive=archive)
        assert kb.get_current_board() == board
    assert _titles() == ["keep me"]
    kb.remove_board(board, archive=archive)
    assert not (kb.board_dir(board) / "kanban.db").exists()
