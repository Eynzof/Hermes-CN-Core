"""Regression: rejected/rolled-back compactions must not advance compression_count or last_compacted_at (CXV-03).

``ContextCompressor._finalize_compressed()`` increments ``compression_count`` and
stamps ``last_compacted_at`` before ``compress_context()`` runs the commit-site
anti-growth guard (``_salvage_or_refuse_grown_transcript``) and the durable DB
commit. If the candidate is refused or rolled back, both counters must revert to
their pre-attempt values so ``session.context_inventory`` and ``prompt_cache_clock``
do not report a compaction that never committed.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.prompt_cache_clock import context_witness
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle


def _build_agent(db, session_id: str):
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        from run_agent import AIAgent

        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            quiet_mode=True,
            persistence=db,
            session_id=session_id,
            skip_context_files=True,
            skip_memory=True,
        )
    agent._compression_feasibility_checked = True
    return agent


def _sample_messages(count: int = 12) -> list[dict]:
    msgs = []
    for idx in range(count):
        role = "user" if idx % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"turn-{idx} " + ("x" * 120)})
    return msgs


@pytest.mark.parametrize(
    ("initial_count", "initial_last_at"),
    [(0, None), (2, 1_700_000_000.5)],
    ids=["never_compacted", "previously_compacted"],
)
def test_would_grow_refusal_rolls_back_compression_count_and_last_compacted_at(
    tmp_path: Path, initial_count: int, initial_last_at: float | None,
) -> None:
    db = storage_handle(tmp_path)
    session_id = f"CXV03_WOULD_GROW_{initial_count}"
    seed_session(db, session_id, "test")
    agent = _build_agent(db, session_id)
    compressor = agent.context_compressor
    compressor.compression_count = initial_count
    compressor.last_compacted_at = initial_last_at
    witness_before = context_witness(agent)

    messages = _sample_messages(16)
    original = [dict(m) for m in messages]
    huge_summary = "## Goal\n" + ("bloated summary token " * 6_000)

    try:
        # Exercise the REAL ContextCompressor.compress() -> _finalize_compressed() path
        # with a stubbed summarizer whose output is larger than the original transcript.
        with patch.object(compressor, "_generate_summary", return_value=huge_summary):
            returned, _sp = agent._compress_context(messages, "sys", approx_tokens=120_000, force=True)

        assert returned == original
        assert compressor._last_compress_refused_would_grow is True
        assert compressor._ineffective_compression_count == 1
        assert compressor.compression_count == initial_count
        assert compressor.last_compacted_at == initial_last_at
        assert context_witness(agent) == witness_before
    finally:
        agent.close()


def test_db_commit_failure_rolls_back_compression_count_and_last_compacted_at(tmp_path: Path) -> None:
    db = storage_handle(tmp_path)
    session_id = "CXV03_COMMIT_FAIL"
    seed_session(db, session_id, "test")
    agent = _build_agent(db, session_id)
    compressor = agent.context_compressor
    compressor.compression_count = 1
    compressor.last_compacted_at = 1_700_000_123.0
    witness_before = context_witness(agent)

    messages = _sample_messages(16)
    original = [dict(m) for m in messages]

    try:
        with (
            patch.object(compressor, "_generate_summary", return_value="## Goal\nShort summary."),
            patch("agent.conversation_compression_archive.commit_compaction", side_effect=RuntimeError("disk full")),
        ):
            returned, _sp = agent._compress_context(messages, "sys", approx_tokens=120_000, force=True)

        assert returned == original
        assert compressor.compression_count == 1
        assert compressor.last_compacted_at == 1_700_000_123.0
        assert context_witness(agent) == witness_before
    finally:
        agent.close()


def test_successful_compaction_still_advances_compression_count_and_last_compacted_at(tmp_path: Path) -> None:
    db = storage_handle(tmp_path)
    session_id = "CXV03_SUCCESS"
    seed_session(db, session_id, "test")
    agent = _build_agent(db, session_id)
    compressor = agent.context_compressor
    assert compressor.compression_count == 0
    assert compressor.last_compacted_at is None

    messages = [
        {"role": "user" if idx % 2 == 0 else "assistant", "content": f"turn-{idx} " + ("payload " * 300)}
        for idx in range(30)
    ]

    try:
        with patch.object(compressor, "_generate_summary", return_value="## Goal\nCompact summary."):
            returned, _sp = agent._compress_context(messages, "sys", approx_tokens=120_000, force=True)

        assert len(returned) < len(messages)
        assert compressor.compression_count == 1
        assert isinstance(compressor.last_compacted_at, float) and compressor.last_compacted_at > 0
    finally:
        agent.close()
