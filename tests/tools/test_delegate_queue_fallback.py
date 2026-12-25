"""At capacity, coordinator mode never falls back to a synchronous run (Stage 3 / M6a, analyze.md §M6.2)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tools import delegate_tool_dispatch as dtd


def _batch(*, role=None, enabled_toolsets=()):
    child = SimpleNamespace(_subagent_id=None)
    parent = SimpleNamespace(
        session_id="sess-1", role=role, enabled_toolsets=enabled_toolsets,
        _oneshot_session=False, _current_turn_user_text="do the thing", request_overrides=None,
    )
    return dtd._Batch(
        task_list=[{"goal": "g"}], children=[(0, {"goal": "g"}, child)], parent_agent=parent,
        creds={}, context=None, top_role="leaf", max_children=1, live_deleg_id="deleg-1",
        live_writers=[], live_paths=[], origin_wake_sid="wake", origin_ui_session_id="ui",
        origin_owner_transport=None, origin_owner_session_record=None,
        origin_session_history_delivery=False, overall_start=0.0,
    )


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    monkeypatch.setattr(dtd, "_resolve_async_wake_sid", lambda *a, **k: "wake")
    monkeypatch.setattr(dtd, "_resolve_async_session_key", lambda *a, **k: ("sk", "ui"))
    monkeypatch.setattr(dtd, "_detach_child", lambda *a, **k: None)
    monkeypatch.setattr(dtd, "_attach_child", lambda *a, **k: None)
    monkeypatch.setattr(dtd, "_dispatch_unit",
                        lambda unit, unit_id, slot_key, routing: {"status": "rejected",
                                                                   "error": "Async delegation capacity reached (10 running)."})
    monkeypatch.setattr("tools.delegate_tool._get_max_async_children", lambda: 10)
    monkeypatch.setattr("tools.delegate_tool_config._get_max_queued_children", lambda: 20)
    monkeypatch.setattr("tools.delegate_tool_config._get_release_slot_on_human_wait", lambda: True)
    monkeypatch.setattr(dtd, "_run_sync_with_note",
                        lambda batch, reason: json.dumps({"status": "sync_fallback", "reason": reason}))


def test_coordinator_refuses_instead_of_running_synchronously():
    payload = json.loads(dtd._dispatch_background(_batch(role="coordinator")))
    assert payload["status"] == "rejected"
    assert "capacity reached" in payload["error"]
    assert "never falls back to a synchronous delegation" in payload["note"]


def test_coordinator_toolset_alone_selects_coordinator_mode():
    payload = json.loads(dtd._dispatch_background(_batch(enabled_toolsets=("coordinator",))))
    assert payload["status"] == "rejected"


def test_non_coordinator_keeps_the_synchronous_fallback():
    payload = json.loads(dtd._dispatch_background(_batch()))
    assert payload == {"status": "sync_fallback", "reason": "at_capacity"}
