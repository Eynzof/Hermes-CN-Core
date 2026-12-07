"""Rows written by another runtime generation may hold raw bytes in columns
this runtime never reads (the 0.9.1 prototype's 0.23 runtime stored
``messages.display_identity`` as a BLOB). Message reads feed JSON APIs, so a
single bytes value must not make the whole transcript unserializable."""

import json
import sqlite3

from hermes_state import SessionDB


def _legacy_db(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("legacy", source="desktop")
    db.append_message("legacy", role="user", content="你好")
    db.append_message("legacy", role="assistant", content="hello")
    raw = sqlite3.connect(tmp_path / "state.db")
    try:
        cols = {r[1] for r in raw.execute("PRAGMA table_info(messages)")}
        if "display_identity" not in cols:
            raw.execute("ALTER TABLE messages ADD COLUMN display_identity BLOB")
        raw.execute(
            "UPDATE messages SET display_identity = ? WHERE session_id = 'legacy'",
            (b"*7K\xa9%\x9b\x89\xe3",),
        )
        raw.commit()
    finally:
        raw.close()
    return db


def test_get_messages_drops_binary_columns_and_stays_json_serializable(tmp_path):
    db = _legacy_db(tmp_path)
    try:
        for kwargs in ({}, {"limit": 500, "latest": True}, {"include_compacted": True}):
            msgs = db.get_messages("legacy", **kwargs)
            assert [m["content"] for m in msgs] == ["你好", "hello"]
            assert all("display_identity" not in m for m in msgs)
            json.dumps(msgs, ensure_ascii=False)
    finally:
        db.close()


def test_get_messages_around_drops_binary_columns(tmp_path):
    db = _legacy_db(tmp_path)
    try:
        first = db.get_messages("legacy")[0]["id"]
        window = db.get_messages_around("legacy", first, window=5)
        json.dumps(window, ensure_ascii=False)
    finally:
        db.close()
