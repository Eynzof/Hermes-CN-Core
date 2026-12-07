"""Rows written by another runtime generation may hold raw bytes in columns
this runtime never reads (the 0.9.1 prototype's 0.23 runtime stored
``messages.display_identity`` as a BLOB). Message reads feed JSON APIs, so a
single bytes value must not make the whole transcript unserializable.

[CN-fork] e3145a62d4 on v0.23.6: the store's row projection (``_WIRE_ROW_KEYS``) leaves the display-index
columns out, so this now pins upstream behaviour through the storage interface."""

import json
import sqlite3

from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_session


def _legacy_db(tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "legacy", "desktop")
    db.messages.append("legacy", NewMessage(role="user", content="你好"))
    db.messages.append("legacy", NewMessage(role="assistant", content="hello"))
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


def test_transcript_rows_drop_binary_columns_and_stay_json_serializable(tmp_path):
    db = _legacy_db(tmp_path)
    try:
        rows = transcript_rows(db, "legacy")
        assert [r["content"] for r in rows] == ["你好", "hello"]
        assert all("display_identity" not in r for r in rows)
        json.dumps(rows, ensure_ascii=False)
    finally:
        db.close()


def test_conversation_replay_stays_json_serializable(tmp_path):
    db = _legacy_db(tmp_path)
    try:
        msgs = conversation(db, "legacy")
        assert [m["content"] for m in msgs] == ["你好", "hello"]
        json.dumps(msgs, ensure_ascii=False)
    finally:
        db.close()
