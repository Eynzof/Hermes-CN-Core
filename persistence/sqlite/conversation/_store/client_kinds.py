"""Optional user-turn origin badges. Never return an admission body or its client label."""
from __future__ import annotations

from typing import Sequence

from persistence.conversation.messages import DISPLAY_CLIENT_KINDS
from persistence.core.identity import MessageId, SessionId
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import _sql_json_extract, _sql_literal
from .sql_common import _id_chunks, _placeholders


def _kind_sql(value: str) -> str:
    cases = " ".join(f"WHEN {_sql_literal(key)} THEN {_sql_literal(kind)}"
                     for key, kind in DISPLAY_CLIENT_KINDS.items())
    return f"CASE {value} {cases} END"


_STORED = _kind_sql(_sql_json_extract("m.display_metadata", "$.client_kind"))
_ADMITTED = _kind_sql(_sql_json_extract("a.payload_json", "$.surface_v1.client.kind"))
_SUBMISSION = _sql_json_extract("m.display_metadata", "$.submission_id")


def _origin_sql(holder: StoreHolder) -> str:
    # Browsing an older store can precede creation of the authority tables. The store
    # already selects the profile. Each physical row (even in a lineage) owns its join.
    if not holder._read_all("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_admissions'"):
        return _STORED
    return f"""COALESCE({_STORED}, (
        SELECT {_ADMITTED} FROM session_admissions a
        WHERE a.admission_id = m.platform_message_id AND a.target_session_id = m.session_id
          AND ({_SUBMISSION} IS NULL OR {_SUBMISSION} = a.request_id)
    ))"""


def message_client_kinds(holder: StoreHolder, ids: Sequence[MessageId]) -> dict[MessageId, str]:
    if not ids:
        return {}
    kind = _origin_sql(holder)
    origins = {}
    for chunk in _id_chunks(ids):
        sql = f"""SELECT m.id, {kind} AS kind FROM messages m
                  WHERE m.role = 'user' AND m.id IN ({_placeholders(chunk)})"""
        for row in holder._read_all(sql, chunk):
            if row["kind"]:
                origins[MessageId(row["id"])] = row["kind"]
    return origins


def session_client_kinds(holder: StoreHolder, ids: Sequence[SessionId]) -> dict[SessionId, tuple[str, str]]:
    if not ids:
        return {}
    # One page query. Walk the (session_id, id) index from each end and stop at the
    # first known user turn, without materializing every transcript in a sidebar page.
    kind = _origin_sql(holder)
    edge = f"""SELECT {kind} AS origin FROM messages m
               WHERE m.session_id = s.id AND m.role = 'user' AND (m.active = 1 OR m.compacted = 1)
                 AND origin IS NOT NULL ORDER BY m.id"""
    origins = {}
    for chunk in _id_chunks(ids):
        sql = f"""SELECT s.id, ({edge} ASC LIMIT 1) AS first_kind, ({edge} DESC LIMIT 1) AS last_kind
                  FROM sessions s WHERE s.id IN ({_placeholders(chunk)})"""
        for row in holder._read_all(sql, chunk):
            if row["first_kind"]:
                origins[SessionId(row["id"])] = (row["first_kind"], row["last_kind"])
    return origins
