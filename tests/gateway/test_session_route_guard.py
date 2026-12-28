"""[CN-fork] P-209: route guard contracts on the real authority and per-profile SQLite store."""
import hashlib
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio

from gateway.session_contract import SessionRef
from hermes_constants import get_hermes_home
from persistence.conversation.sessions import ReplaceSessionConfig
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages
from tests.gateway.test_session_follow_profile_config import _owner, _route
from tests.gateway.test_session_mutation_model_route import _bind_resolver, _pick

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("authority_cwd_in_tmp")]
DEFAULT = "qwen3.8-flash-next-abliterated-v2-iq4-xs"
PICK = "huihui-qwen4-35b-a3b-abliterated-ud-q6_k_xl"
URL = "http://127.0.0.1:1/v1"
PROVIDER = "custom:strata"


def configure(home, model=DEFAULT, url=URL, provider=PROVIDER, **other):
    block = {"default": model, "provider": provider, "base_url": url, "api_mode": "chat_completions"}
    config = {"model": block, "providers": {"strata": {"name": "Strata", "base_url": url,
              "api_key": "local-test", "api_mode": "chat_completions"}}, **other}
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")


@pytest_asyncio.fixture
async def bot(monkeypatch):
    from gateway import run
    from agent import models_dev

    home = get_hermes_home()
    home.mkdir(exist_ok=True, parents=True)
    monkeypatch.setattr(run, "_hermes_home", home)
    monkeypatch.setattr(models_dev, "fetch_models_dev", lambda *args, **kwargs: {})
    configure(home)
    sessions, runner, authority, owner = _owner(home)
    _bind_resolver(runner)
    authority._schedule = lambda ref: None
    evicted = []
    runner._evict_cached_agent = evicted.append
    try:
        created = await owner.dispatch({"id": "c", "method": "session.create", "params": {
            "request_id": "bot", "source": "gui", "toolsets": [], "cwd": str(home),
            "title": "Bot Chat", "follow_profile_config": True}})
        assert "result" in created, created
        sid = created["result"]["session_id"]
        ref = SessionRef(authority.profile_id, sid)
        live = authority.sessions[sid]

        async def rpc(method, **params):
            return await owner.dispatch({"id": "r", "method": method, "params": dict(session_id=sid, **params)})

        async def pick(model, request_id="pick", **fields):
            return await _pick(owner, authority, sid, dict(model=model, **fields), request_id=request_id)

        yield SimpleNamespace(home=home, runner=runner, owner=owner, store=authority.persistence,
                              authority=authority, ref=ref, sid=sid, live=live, rpc=rpc, pick=pick,
                              created=created["result"], evicted=evicted)
    finally:
        await owner.close()
        sessions.close_all_db_handles()


def split(bot, *, after=False, **fields):
    saved = {"model": PICK, "provider": "strata", "base_url": URL, "api_mode": "chat_completions",
             "composer_override_profile": {"model": DEFAULT, "provider": PROVIDER},
             "gateway_runtime": {"model": DEFAULT if after else "one-shot", "provider": "custom"},
             "follow_profile_config": True, **fields}
    bot.store.sessions.replace_session_config(bot.sid, ReplaceSessionConfig(saved, DEFAULT if after else PICK))


def token(sid, model):
    value = json.dumps([sid, model, PROVIDER, URL, "chat_completions"], separators=(",", ":"))
    return "rt1:" + hashlib.sha256(value.encode()).hexdigest()[:32]


async def test_route_snapshot_and_value_token(bot):
    expected = token(bot.sid, DEFAULT)
    for info in (bot.created["info"], (await bot.rpc("session.info"))["result"],
                 (await bot.rpc("session.stats"))["result"], (await bot.rpc("session.resume"))["result"]["info"]):
        assert info["route"]["token"] == expected
        assert info["route"]["model"] == info["model"] == DEFAULT
        assert info["route"]["provider"] == info["provider"] == PROVIDER
        assert info["route"]["source"] == "profile_default"
    configure(bot.home, provider="strata", display={"skin": "other"})
    assert (await bot.rpc("session.info"))["result"]["route"]["token"] == expected
    configure(bot.home, provider="custom")
    assert (await bot.rpc("session.stats"))["result"]["route"]["token"] == expected


@pytest.mark.parametrize(("name", "after"), [("chief", False), ("chief", True), ("archivist", False),
                                             ("cfo", False), ("researcher", False), ("memo", False)])
@pytest.mark.parametrize("opened", [True, False])
async def test_legacy_pick_on_open_and_direct_claim(bot, name, after, opened):
    split(bot, after=after, bot_name=name)
    if opened:
        info = (await bot.rpc("session.resume"))["result"]["info"]
        assert info["route"]["source"] == "session_pick"
        assert info["route"]["model"] == PICK
    else:
        assert "result" in await bot.rpc("prompt.submit", text="hello", submission_id=name)
        claimed, _ = await bot.authority._claim_next(bot.ref, bot.live)
        assert claimed["status"] == "started"
    assert _route(bot.runner, bot.live)[0] == PICK
    policy = bot.store.bindings.receipt(bot.sid).policy
    block = json.loads(policy["config_json"])["model"]
    assert block["default"] == policy["model"] == PICK
    assert block["selection_profile"] == [DEFAULT, PROVIDER]
    row = bot.store.sessions.get(bot.sid)
    assert row.model == row.model_config["model"] == row.model_config["gateway_runtime"]["model"] == PICK
    assert "composer_override_profile" not in row.model_config
    assert "model" in bot.store.runtime.policy_picks(bot.sid)


@pytest.mark.parametrize("model", ["qwen --provider custom:strata", "x--provider", "a\tb", " a", "x\n"])
async def test_invalid_model_cannot_enter_policy(bot, model):
    result = await bot.pick(model)
    assert result["error"]["data"] == {"reason": "invalid_params", "field": "payload.model",
                                        "detail": "model id must not contain flags or whitespace"}


async def test_stale_rewind_preserves_history(bot):
    row_id, _ = seed_messages(bot.store, bot.sid, {"role": "user", "content": "hello"},
                              {"role": "assistant", "content": "hi"})
    before = transcript_rows(bot.store, bot.sid)
    row = bot.store.sessions.get(bot.sid)
    result = await bot.rpc("session.mutate", request_id="edit", operation="rewind",
                           expected_revision=row.runtime_revision, expected_generation=row.runtime_generation,
                           payload={"target_message_id": row_id, "expected_route": "stale"})
    assert result["error"]["code"] == 4009
    assert transcript_rows(bot.store, bot.sid) == before


def frames(bot, mark, kind):
    replay = bot.live.event_stream.since(*mark)
    return [item["payload"] for item in replay["events"] if item["type"] == kind]


async def submit(bot, expected, name="turn"):
    return await bot.rpc("prompt.submit", text="hello", submission_id=name, expected_route=expected)


async def test_refusal_is_lossless_and_retry_is_bound_to_assertion(bot):
    from hermes_cli.gateway_client import rpc_error

    mark = bot.live.event_stream.watermark()
    rejected = (await submit(bot, "old"))["error"]
    assert rejected["code"] == 4009 and rejected["message"] == "route_mismatch"
    data = rejected["data"]
    assert data["admitted"] is False and data["expected_route"] == "old"
    route = data["route"]
    for key in ("model", "provider", "source", "revision", "token"):
        assert data["actual_" + key] == route[key]
    assert rpc_error(rejected).data == data
    assert frames(bot, mark, "session.info")[-1]["route"] == route
    assert bot.store.admissions.list(session_id=bot.sid, pending_only=False) == []
    first = await submit(bot, route["token"])
    assert "result" in first, first
    configure(bot.home, "different")
    assert await submit(bot, route["token"]) == first
    assert (await submit(bot, "different"))["error"]["message"] == "admission_conflict"
    assert transcript_rows(bot.store, bot.sid) == []


async def test_replace_queued_refuses_before_cancelling_and_replays(bot):
    original = token(bot.sid, DEFAULT)
    first = (await submit(bot, original))["result"]
    params = dict(admission_id=first["admission_id"], submission_id="edit", text="changed")
    stale = await bot.rpc("prompt.replace_queued", expected_route="stale", **params)
    assert stale["error"]["code"] == 4009
    assert bot.store.admissions.get(admission_id=first["admission_id"]).status == "queued"
    edited = await bot.rpc("prompt.replace_queued", expected_route=original, **params)
    assert "result" in edited, edited
    configure(bot.home, "different")
    assert await bot.rpc("prompt.replace_queued", expected_route=original, **params) == edited
    conflict = await bot.rpc("prompt.replace_queued", expected_route="different", **params)
    assert conflict["error"]["message"] == "admission_conflict"


async def check_closed(bot, aid, expected_model):
    from gateway.session_results import admission_result

    mark = bot.live.event_stream.watermark()
    claimed, _ = await bot.authority._claim_next(bot.ref, bot.live)
    assert claimed is False
    assert bot.store.admissions.get(admission_id=aid).outcome == "failed"
    result = admission_result(bot.store, aid)["result"]
    assert result["reason_code"] == "route_mismatch" and result["api_calls"] == 0
    assert result["status"] == "failed" and result["route"]["model"] == expected_model
    assert transcript_rows(bot.store, bot.sid) == []
    error = frames(bot, mark, "error")[-1]
    assert (error["code"], error["reason"]) == (4009, "route_mismatch")
    assert error["route"] == frames(bot, mark, "session.info")[-1]["route"]
    assert not frames(bot, mark, "message.start")


async def test_profile_change_while_queued_fails_before_claim(bot, monkeypatch):
    queued = (await submit(bot, token(bot.sid, DEFAULT)))["result"]
    configure(bot.home, "different")
    monkeypatch.setattr(type(bot.store.admissions), "claim", lambda *a, **kw: pytest.fail("claim called"))
    await check_closed(bot, queued["admission_id"], "different")


async def defer(bot):
    from gateway.session_deferred_pick import defer_pick

    row = bot.store.sessions.get(bot.sid)
    return defer_pick(bot.authority, bot.owner.actor, bot.ref, {
        "request_id": "later", "session_id": bot.sid, "operation": "model",
        "expected_revision": row.runtime_revision, "expected_generation": row.runtime_generation,
        "payload": {"model": PICK, "provider": PROVIDER}})


def guard(monkeypatch):
    from hermes_cli.model_selection_guards import SelectionWarning

    monkeypatch.setattr("hermes_cli.model_selection_guards.selection_warnings",
                        lambda *a, **kw: [SelectionWarning("cost", "cost", PICK, PROVIDER, "confirm")])


async def test_pending_target_binds_next_input_and_confirmation_refuses_claim(bot, monkeypatch):
    result = await defer(bot)
    pending = result["route"]["pending"]
    # [CN-fork] P-209: ACP reads the receipt's target, Composer reads the active RouteView.
    assert result["status"] == "deferred" and result["model"] == PICK
    assert result["route"]["model"] == DEFAULT
    assert pending == dict(model=PICK, provider=PROVIDER, state="queued", token=token(bot.sid, PICK))
    stale = (await submit(bot, result["route"]["token"]))["error"]
    assert stale["code"] == 4009 and stale["data"]["route"]["pending"] == pending
    queued = await submit(bot, pending["token"])
    guard(monkeypatch)
    await check_closed(bot, queued["result"]["admission_id"], DEFAULT)
    info = (await bot.rpc("session.info"))["result"]
    assert info["route"]["pending"]["state"] == "awaiting_confirm"


@pytest.mark.parametrize("reason", ["moved", "removed", "cost", "incomplete", "once", "default", "receipt", "deferred"])
async def test_unproven_pick_never_changes_policy(bot, monkeypatch, reason):
    if reason == "receipt":
        await bot.pick(PICK, "first", provider=PROVIDER)
        await bot.pick("reset", "reset")
        assert "model" in bot.store.runtime.policy_picks(bot.sid)
    if reason == "deferred":
        await defer(bot)
    split(bot)
    prepare = {
        "moved": lambda: configure(bot.home, url="http://127.0.0.1:2/v1"),
        "removed": lambda: configure(bot.home, providers={}),
        "cost": lambda: guard(monkeypatch),
        "incomplete": lambda: split(bot, model=None),
        "once": lambda: split(bot, composer_override_profile=None, gateway_runtime={"model": "one-shot"}),
        "default": lambda: configure(bot.home, "different"),
    }
    if reason in prepare:
        prepare[reason]()
    info = (await bot.rpc("session.resume"))["result"]["info"]
    assert info["route"]["model"] == ("different" if reason == "default" else DEFAULT)
    if reason in {"moved", "removed", "cost", "incomplete"}:
        assert info["route"]["conflict"]["reason"]
        assert bot.store.sessions.get(bot.sid).model_config["composer_override_profile"]
    else:
        assert not info["route"].get("conflict")


async def test_noop_reset_cleans_marker_before_next_open(bot):
    split(bot, after=True)
    bot.evicted.clear()
    result = await bot.pick("reset")
    assert result["result"]["status"] == "noop"
    data = bot.store.sessions.get(bot.sid).model_config
    assert "composer_override_profile" not in data
    assert data["model"] == data["gateway_runtime"]["model"] == DEFAULT
    assert (await bot.rpc("session.resume"))["result"]["info"]["model"] == DEFAULT
    assert not bot.evicted


@pytest.mark.parametrize(("model", "provider"), [("qwen3:32b", PROVIDER), ("vendor/model:free", PROVIDER),
                                                  (PICK, "strata"), ("default", "moa")])
async def test_structured_model_pick_preserves_exact_id(bot, model, provider):
    reply = await bot.pick(model, provider=provider)
    assert "result" in reply, reply
    result = reply["result"]
    row = bot.store.sessions.get(bot.sid)
    assert row.model == row.model_config["model"] == model, result
    assert result["route"]["model"] == model
    assert result["provider"] == result["route"]["provider"] == ("moa" if provider == "moa" else PROVIDER)
    assert (await bot.rpc("session.stats"))["result"]["route"] == result["route"]


async def test_noop_guard_and_cache(bot, monkeypatch):
    guard(monkeypatch)
    bot.evicted.clear()
    result = await bot.pick(DEFAULT, provider=PROVIDER)
    assert "result" in result and not result["result"].get("confirm_required"), result
    assert not bot.evicted
    reply = await bot.pick(PICK, "guarded", provider=PROVIDER)
    assert reply["result"]["confirm_required"]
    assert not bot.evicted
    accepted = await bot.pick(PICK, "accepted", provider=PROVIDER, confirm=reply["result"]["confirm"])
    assert accepted["result"]["model"] == PICK
    assert bot.evicted == [bot.live.route]


async def test_rest_snapshot_uses_policy_and_live_profile_without_mutation(bot):
    from hermes_cli.web_routers.sessions import get_session_detail

    split(bot, after=True)
    before = bot.store.sessions.get(bot.sid)
    configure(bot.home, "different")
    detail = await get_session_detail(bot.sid)
    assert detail["route"] == (await bot.rpc("session.info"))["result"]["route"]
    assert detail["model"] == "different" and detail["provider"] == PROVIDER
    assert bot.store.sessions.get(bot.sid) == before


async def test_creation_and_lazy_selection_are_consistent(bot):
    created = await bot.owner.dispatch({"id": 1, "method": "session.create", "params": {
        "request_id": "another", "source": "gui", "cwd": str(bot.home), "toolsets": [],
        "model": PICK, "provider": PROVIDER, "follow_profile_config": True}})
    sid = created["result"]["session_id"]
    config = json.loads(bot.store.bindings.receipt(sid).policy["config_json"])
    assert config["model"]["default"] == PICK
    assert created["result"]["info"]["route"]["token"] == token(sid, PICK)
    assert bot.store.sessions.get(sid).model_config["gateway_runtime"]["model"] == PICK


async def test_legacy_tui_cannot_write_or_execute_canonical_row(bot, monkeypatch):
    from threading import RLock
    from persistence.core.errors import AuthorityRefusal
    from tui_gateway import server

    before = bot.store.sessions.get(bot.sid)
    agent = SimpleNamespace(model="stale", provider="custom", _session_db=bot.store)
    session = {"agent": agent, "session_key": bot.sid, "running": False, "history": [],
               "profile_home": str(bot.home), "history_lock": RLock()}
    monkeypatch.setitem(server._sessions, bot.sid, session)
    for method, params in (("config.set", {"key": "model", "value": "new"}),
                           ("prompt.submit", {"text": "never execute"})):
        answer = server.handle_request({"id": 1, "method": method, "params": {"session_id": bot.sid, **params}})
        assert answer["error"]["data"]["reason"] == "runtime_coordination_required", answer
    with pytest.raises(AuthorityRefusal, match="runtime_coordination_required"):
        server._persist_live_session_runtime(session)
    assert server._admit_prompt_turn(bot.sid, session, "synthetic", [], None, None, None,
                                     report_ownership_refusal=False) is None
    assert bot.store.sessions.get(bot.sid) == before
    assert not transcript_rows(bot.store, bot.sid)


async def test_recovery_never_crosses_session_or_profile(tmp_path):
    from gateway.run_turn_prepare import _recover_or_remember_model
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from tests.gateway.test_empty_model_recovery import _make_runner

    runner = _make_runner()
    assert _recover_or_remember_model(runner, "same", "first") == "first"
    assert _recover_or_remember_model(runner, "other", "") == ""
    assert _recover_or_remember_model(runner, "*", "") == ""
    scope = set_hermes_home_override(tmp_path / "another-home")
    try:
        assert _recover_or_remember_model(runner, "same", "") == ""
        assert _recover_or_remember_model(runner, "same", "second") == "second"
        assert _recover_or_remember_model(runner, "same", "") == "second"
    finally:
        reset_hermes_home_override(scope)
    assert _recover_or_remember_model(runner, "same", "") == "first"


async def test_deferred_choice_is_the_claimed_route_and_bound_to_one_profile_read(bot):
    from gateway.route_guard.gates import claim_scope
    pending = (await defer(bot))["route"]["pending"]
    assert "result" in await submit(bot, pending["token"])
    claimed, _ = await bot.authority._claim_next(bot.ref, bot.live)
    assert claimed["status"] == "started"
    assert bot.live.route_claim.route["token"] == pending["token"]
    configure(bot.home, "late-edit")
    with claim_scope(bot.live.route_claim):
        assert _route(bot.runner, bot.live)[0] == PICK
    assert (await bot.rpc("session.info"))["result"]["model"] == "late-edit"


async def test_exact_retry_does_not_evict_published_agent(bot):
    row = bot.store.sessions.get(bot.sid)
    params = dict(request_id="same-token", operation="model", expected_revision=row.runtime_revision,
                  expected_generation=row.runtime_generation, payload={"model": DEFAULT, "provider": PROVIDER})
    bot.evicted.clear()
    first = await bot.rpc("session.mutate", **params)
    assert "result" in first
    assert await bot.rpc("session.mutate", **params) == first
    assert not bot.evicted


async def test_concrete_primary_rejects_incomplete_or_changed_transport(bot):
    from gateway.route_guard.execution import check_agent
    selected = bot.created["info"]["route"]
    config = json.loads((bot.home / "config.yaml").read_text(encoding="utf-8"))
    actual = dict(model=DEFAULT, provider="custom", requested_provider=PROVIDER, base_url=URL,
                  api_mode="chat_completions")
    assert check_agent(SimpleNamespace(**actual), selected, config)
    for mismatch in (dict(base_url=""), dict(base_url="http://127.0.0.1:2/v1"),
                     dict(api_mode=""), dict(api_mode="responses"), dict(provider="moa"), dict(model=PICK)):
        assert not check_agent(SimpleNamespace(**(actual | mismatch)), selected, config)


async def test_late_sync_without_a_claim_never_replaces_selection(bot):
    from gateway.run_turn_prepare import GatewayTurnPrepareMixin
    before = bot.store.sessions.get(bot.sid)
    agent = SimpleNamespace(model="accidental", provider="other", base_url="", api_mode="chat_completions")
    GatewayTurnPrepareMixin._sync_session_model_from_agent(SimpleNamespace(persistence=bot.store), bot.sid, agent)
    assert bot.store.sessions.get(bot.sid) == before


async def test_rest_pre_policy_heals_custom_with_owner_catalog_only(bot):
    from hermes_cli.web_routers.sessions import get_session_detail
    from tests.fixtures.storage_seed import seed_session
    sid = seed_session(bot.store, "before-policy", "tui", model=PICK,
                       model_config={"provider": "custom", "base_url": URL, "api_mode": "chat_completions"})
    before = bot.store.sessions.get(sid)
    detail = await get_session_detail(sid)
    assert detail["route"]["revision"] == 0
    assert detail["provider"] == detail["route"]["provider"] == PROVIDER
    assert detail["route"]["token"] == token(sid, PICK)
    assert bot.store.sessions.get(sid) == before
    assert not bot.store.bindings.binding_marks(sid).policy


async def test_background_claim_migrates_secondary_bot_without_rpc_context(monkeypatch):
    from agent import models_dev, secret_scope
    from gateway import run
    from gateway.config import GatewayConfig

    home = get_hermes_home()
    chief = home / "profiles" / "chief"
    chief.mkdir(parents=True)
    configure(home, "launch-only", url="http://127.0.0.1:2/v1")
    configure(chief)
    monkeypatch.setattr(run, "_hermes_home", home)
    monkeypatch.setattr(models_dev, "fetch_models_dev", lambda *args, **kwargs: {})
    with run._profile_runtime_scope(chief):
        sessions, runner, authority, owner = _owner(chief, profile_id=str(chief))
    runner.config = GatewayConfig(multiplex_profiles=True)
    _bind_resolver(runner)
    authority._schedule = lambda ref: None
    prev = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)
    try:
        made = await owner.dispatch({"id": 1, "method": "session.create", "params": {
            "source": "gui", "title": "Bot Chat", "request_id": "chief", "toolsets": [],
            "cwd": str(chief), "follow_profile_config": True}})
        assert "result" in made, made
        sid = made["result"]["session_id"]
        assert authority.persistence.scope.profile_dir.resolve() == chief.resolve()
        split(SimpleNamespace(sid=sid, store=authority.persistence), after=True)
        sent = await owner.dispatch({"id": 2, "method": "prompt.submit", "params": {
            "session_id": sid, "submission_id": "chief-direct", "text": "hello"}})
        assert "result" in sent, sent
        assert secret_scope.current_secret_scope() is None
        live = authority.sessions[sid]
        head, _ = await authority._claim_next(SessionRef(str(chief), sid), live)
        assert head["status"] == "started"
        assert live.route_claim.route["model"] == PICK
        assert not getattr(live, "route_conflict", None)
        assert authority.persistence.bindings.receipt(sid).policy["model"] == PICK
        assert secret_scope.current_secret_scope() is None
    finally:
        secret_scope.set_multiplex_active(prev)
        await owner.close()
        sessions.close_all_db_handles()


@pytest.mark.parametrize("model", ["a\nb", "bad id", "bad--provider", " qwen3:32b"])
async def test_create_refuses_unstructured_model_before_resolving_alias(bot, model):
    reply = await bot.owner.dispatch({"id": 2, "method": "session.create", "params": {
        "source": "gui", "request_id": "bad", "model": model, "cwd": str(bot.home)}})
    assert reply["error"]["data"]["reason"] == "invalid_params", reply
    assert reply["error"]["data"]["field"] == "model"


async def test_create_cannot_bypass_protected_pick_or_leave_a_row(bot):
    from persistence.authority.bindings import local_session_id

    params = {"source": "gui", "request_id": "protected", "model": "llama-4-contributor",
              "provider": PROVIDER, "cwd": str(bot.home)}
    sid = local_session_id(bot.authority.profile_id, bot.owner.actor.subject, "protected")
    reply = await bot.owner.dispatch({"id": 2, "method": "session.create", "params": params})
    assert reply["error"]["data"]["reason"] == "confirmation_required", reply
    assert bot.store.sessions.get(sid) is None
    # A profile default is already selected, even when the client spells its provider differently.
    configure(bot.home, params["model"], provider="strata")
    result = await bot.owner.dispatch({"id": 3, "method": "session.create", "params": params})
    assert result["result"]["info"]["model"] == params["model"]


async def test_unqualified_custom_marker_does_not_borrow_the_new_endpoint(bot):
    from gateway.route_guard.view import target_matches
    profile = json.loads((bot.home / "config.yaml").read_text())
    assert target_matches([DEFAULT, "strata"], profile)
    assert not target_matches([DEFAULT, "custom"], profile)
    split(bot, composer_override_profile={"model": DEFAULT, "provider": "custom"})
    info = (await bot.rpc("session.resume"))["result"]["info"]
    assert info["route"]["model"] == DEFAULT


@pytest.mark.parametrize("provider", ["anthropic", "deepseek"])
async def test_pending_preview_is_the_resolved_pick_including_alias_and_wire_mode(bot, monkeypatch, provider):
    from gateway.session_deferred_pick import defer_pick
    from hermes_cli import model_switch

    def resolve(**kwargs):
        return model_switch.ModelSwitchResult(success=True, new_model="expanded-model", target_provider=provider,
                                              base_url="https://mirror.invalid/v1",
                                              api_mode="anthropic_messages" if provider == "anthropic" else "chat_completions")

    monkeypatch.setattr(model_switch, "switch_model", resolve)
    result = defer_pick(bot.authority, bot.owner.actor, bot.ref, {
        "request_id": "cross-provider", "payload": {"model": "short", "provider": provider}})
    pending = result["route"]["pending"]
    assert result["model"] == pending["model"] == "expanded-model"
    assert result["provider"] == pending["provider"] == provider
    assert (await bot.rpc("session.info"))["result"]["route"]["pending"] == pending
    assert "result" in await submit(bot, pending["token"])
    head, _ = await bot.authority._claim_next(bot.ref, bot.live)
    assert head["status"] == "started"
    assert bot.live.route_claim.route["token"] == pending["token"]


async def test_refresh_projects_the_same_read_as_its_settings(bot, monkeypatch):
    from gateway import session_local
    from gateway.session_policy_refresh import commit_refresh

    configure(bot.home, "before-refresh", agent={"max_turns": 81})
    load = session_local.load_profile_config

    def moving_profile(home):
        profile = load(home)
        configure(home, "later-edit", agent={"max_turns": 82})
        return profile

    monkeypatch.setattr(session_local, "load_profile_config", moving_profile)
    assert await commit_refresh(bot.authority, bot.ref)
    assert bot.store.sessions.get(bot.sid).model == "before-refresh"
    assert (await bot.rpc("session.info"))["result"]["model"] == "later-edit"


async def test_model_replay_skips_a_detached_session_and_reads_receipt_off_loop(bot, monkeypatch):
    import threading
    from gateway.session_mutations import _project_result
    from gateway import session_local

    bindings = type(bot.store.bindings)
    original, readers = bindings.receipt, []
    owner = threading.get_ident()

    def receipt(self, *args, **kwargs):
        readers.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(bindings, "receipt", receipt)
    monkeypatch.setattr(session_local, "publish_local_session_info", lambda *a: None)
    result = {"execution_generation": bot.store.sessions.get(bot.sid).runtime_generation, "route": bot.created["info"]["route"]}
    for live in (bot.live, None):
        await _project_result(bot.authority, bot.ref, live, {"operation": "model"}, result, None, applied=False)
    assert readers and owner not in readers
    assert not bot.evicted


async def test_frozen_bot_adoption_records_canonical_default(bot):
    from dataclasses import replace
    from gateway.session_policy import restore_policy
    from gateway.session_local_migration import follow_bot_chat

    frozen = replace(restore_policy(bot.store.bindings.receipt(bot.sid).policy), request_json='{"source":"gui"}')
    configure(bot.home, provider="strata")
    profile = json.loads((bot.home / "config.yaml").read_text())
    adopted = follow_bot_chat(bot.authority, bot.sid, frozen, profile, picked={"model"})
    assert json.loads(adopted.config_json)["model"]["selection_profile"] == [DEFAULT, PROVIDER]


async def test_deferred_alias_records_only_resolved_public_fields(bot):
    from gateway.session_deferred_pick import defer_pick

    alias = {"model": "expanded-id", "provider": "custom", "base_url": "http://127.0.0.1:2/v1",
             "api_key": "alias-credential"}
    configure(bot.home, model_aliases={"named-shortcut": alias})
    reply = defer_pick(bot.authority, bot.owner.actor, bot.ref, {
        "request_id": "defer-alias", "payload": {"model": "named-shortcut"}})
    pending = reply["route"]["pending"]
    assert pending["model"] == reply["model"] == alias["model"]
    stored = bot.store.runtime.deferred_pick(bot.sid).pick
    assert alias["api_key"] not in json.dumps([reply, stored])
    assert "result" in await submit(bot, pending["token"])
    head, _ = await bot.authority._claim_next(bot.ref, bot.live)
    assert head["status"] == "started"
    assert bot.live.route_claim.route["token"] == pending["token"]
    assert bot.live.route_claim.route["base_url"] == alias["base_url"]
