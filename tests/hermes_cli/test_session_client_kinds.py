"""Client kind is a per-user-turn display label. Only the serving profile's own receipts count."""
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.response_filters import persisted_user_metadata_for_event
from gateway.session_display import submission_turn_scope
from gateway.session_surface import admit_surface, surface_turn_scope
from hermes_cli.web_routers.profiles import sessions_router
from hermes_cli.web_routers.sessions import list_router, manage_router
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session, settle_claim


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    app = FastAPI()
    app.include_router(list_router)
    app.include_router(manage_router)
    app.include_router(sessions_router)
    with TestClient(app) as client:
        yield home, client


def _admit(store, epoch, sid, request, kind):
    payload = {"text": request, "surface_v1": {"client": {"kind": kind, "name": "private-device",
                                                          "version": "secret-version"}}}
    record, _ = store.admissions.admit(epoch=epoch, principal_id="test", session_id=sid,
                                       request_id=request, payload=payload)
    settle_claim(store, store.admissions.claim(epoch=epoch, session_id=sid))
    return record.admission_id


def _message(text, admission=None, **metadata):
    return {"role": "user", "content": text, "platform_message_id": admission,
            "display_metadata": metadata}


def test_history_and_summary_check_admission_scope_and_return_only_known_kinds(env):
    home, client = env
    work = home / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}", encoding="utf-8")
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "chat", "gui")
        epoch = store.runtime.begin_epoch(instance_id="default")
        foreign = _admit(store, epoch, "chat", "phone", "mobile")
        seed_messages(store, "chat", _message("phone", foreign, submission_id="phone"))
    with open_persistence(profile_scope(home=work)) as store:
        seed_session(store, "chat", "gui")
        seed_session(store, "other", "gui")
        epoch = store.runtime.begin_epoch(instance_id="work")
        other = _admit(store, epoch, "other", "echo", "desktop")
        first = _admit(store, epoch, "chat", "first", "webapp")
        wrong = _admit(store, epoch, "chat", "actual", "mobile")
        invalid = _admit(store, epoch, "chat", "invalid", {"kind": "private-device"})
        last = _admit(store, epoch, "chat", "last", "tui")
        seed_messages(store, "chat",
                      _message("elsewhere", foreign, submission_id="phone"),
                      _message("other", other, submission_id="echo"),
                      _message("first", first, submission_id="first"),
                      _message("wrong", wrong, submission_id="mismatch"),
                      _message("invalid", invalid, client_kind="private-device"),
                      _message("last", last),
                      {"role": "assistant", "content": "reply", "display_metadata": {"client_kind": "mobile"}},
                      _message("unknown"))
    history = client.get("/api/sessions/chat/messages?profile=work")
    assert history.status_code == 200
    assert [row.get("client_kind") for row in history.json()["messages"]] == [
        None, None, "web", None, None, "cli", None, None]
    assert client.get("/api/sessions/chat/messages").json()["messages"][0]["client_kind"] == "mobile"
    listing = client.get("/api/sessions?profile=work")
    rows = {row["id"]: row for row in listing.json()["sessions"]}
    assert (rows["chat"]["initiated_client_kind"], rows["chat"]["last_client_kind"]) == ("web", "cli")
    assert not rows["other"].get("initiated_client_kind") and not rows["other"].get("last_client_kind")
    for response in (listing, history):
        assert "private-device" not in response.text and "secret-version" not in response.text
        assert "surface_v1" not in response.text and "payload_json" not in response.text


def test_user_metadata_is_bound_to_one_admission_and_survives_receipt_retirement(env):
    home, client = env
    label = {"kind": "mobile", "name": "private-device", "version": "1.0"}
    surface = admit_surface({"client": label})["surface_v1"]
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "chat", "gui")
        epoch = store.runtime.begin_epoch(instance_id="test")
        admission = _admit(store, epoch, "chat", "submit", "desktop")
        with surface_turn_scope(surface), submission_turn_scope(admission, "submit"):
            metadata = persisted_user_metadata_for_event(SimpleNamespace(message_id=admission))
            assert metadata == {"submission_id": "submit", "client_kind": "mobile"}
            assert persisted_user_metadata_for_event(SimpleNamespace(message_id="other")) == {}
        seed_messages(store, "chat", _message("sent", admission, **metadata))
    # A durable marker wins even before retirement. Simulate the old receipt being pruned.
    url = "/api/sessions/chat/messages?tail=1&limit=1"
    assert client.get(url).json()["messages"][0]["client_kind"] == "mobile"
    with sqlite3.connect(home / "state.db") as db:
        db.execute("DELETE FROM session_admissions WHERE admission_id = ?", (admission,))
    db.close()
    assert client.get(url).json()["messages"][0]["client_kind"] == "mobile"
    row = client.get("/api/sessions?full=1").json()["sessions"][0]
    assert row["initiated_client_kind"] == row["last_client_kind"] == "mobile"


@pytest.mark.parametrize("view", ["around", "single"])
def test_message_views_normalize_receipts_and_remove_untrusted_markers(env, view):
    home, client = env
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "chat", "gui")
        epoch = store.runtime.begin_epoch(instance_id="test")
        receipt = _admit(store, epoch, "chat", "legacy", "webapp")
        seed_messages(store, "chat", _message("phone", client_kind="mobile", submission_id="phone"),
                      _message("legacy", receipt, submission_id="legacy"),
                      _message("bad", client_kind={"label": "private-device"}),
                      {"role": "assistant", "content": "reply", "display_metadata": {"client_kind": "tui"}})
    url = "/api/sessions/chat/messages"
    ids = [row["id"] for row in client.get(url).json()["messages"]]
    assert len(ids) == 4
    if view == "around":
        rows = client.get(f"{url}/around", params={"row_id": ids[0]}).json()["messages"]
    else:
        rows = [client.get(f"{url}/{key}").json()["message"] for key in ids]
    assert [row.get("client_kind") for row in rows] == ["mobile", "web", None, None]
    assert rows[0]["display_metadata"]["submission_id"] == "phone"
    assert all("client_kind" not in (row.get("display_metadata") or {}) for row in rows)
    assert "private-device" not in str(rows)


@pytest.mark.parametrize("view", ["detail", "profiles", "sidebar"])
def test_session_views_keep_origin_lookup_inside_each_profile(env, view):
    home, client = env
    work = home / "profiles" / "work"
    work.mkdir(parents=True)
    for root, origin in ((home, "mobile"), (work, "desktop")):
        (root / "config.yaml").write_text("{}", encoding="utf-8")
        with open_persistence(profile_scope(home=root)) as store:
            seed_session(store, "chat", "gui")
            epoch = store.runtime.begin_epoch(instance_id="test")
            receipt = _admit(store, epoch, "chat", "first", origin)
            seed_messages(store, "chat", _message("first", receipt), _message("last", client_kind="tui"))
    if view == "detail":
        rows = [client.get("/api/sessions/chat", params={"profile": profile}).json()
                for profile in ("default", "work")]
    elif view == "profiles":
        rows = client.get("/api/profiles/sessions").json()["sessions"]
    else:
        rows = client.get("/api/profiles/sessions/sidebar").json()["recents"]["sessions"]
    assert {row["profile"]: (row.get("initiated_client_kind"), row.get("last_client_kind"))
            for row in rows if row["id"] == "chat"} == {"default": ("mobile", "cli"), "work": ("desktop", "cli")}
