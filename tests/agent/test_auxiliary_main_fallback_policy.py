"""Real task config and SDK requests, with only the HTTP transport replaced."""

import json
from itertools import groupby
from unittest.mock import Mock

import httpx
import openai
import pytest

from agent import auxiliary_client as aux
from agent.plugin_llm import PluginLlm
from hermes_cli import config, plugins


_TASK = "probe_classify"
_MESSAGES = [{"role": "user", "content": "classify"}]
_STRUCTURED = dict(instructions="classify", input=[{"type": "text", "text": "hi"}], json_mode=True, task=_TASK)
_SPARE = {"provider": "custom:spare", "model": "backup"}


@pytest.fixture
def routes(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    plugin = home / "plugins" / "probe"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: probe\nversion: '1.0'\n")
    (plugin / "__init__.py").write_text(
        "def register(ctx):\n"
        f"    ctx.register_auxiliary_task('{_TASK}', display_name='Classify', description='probe')\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(plugins, "get_bundled_plugins_dir", lambda: tmp_path / "empty")
    monkeypatch.setattr(plugins.PluginManager, "_scan_entry_points", lambda self: [])
    plugins._reset_plugin_managers_for_tests()
    aux._reset_aux_unhealthy_cache()
    seen = []
    faults = {}

    def send(request):
        model = json.loads(request.content)["model"]
        assert request.url.port == {"conversation": 9001, "primary": 9002, "backup": 9003}[model]
        seen.append(model)
        if faults.get(model) == "timeout":
            raise httpx.ReadTimeout("primary timed out", request=request)
        if faults.get(model) == 429:
            return httpx.Response(429, json={"error": {"message": f"{model} rate limit exceeded"}})
        return httpx.Response(200, json={
            "id": "probe", "created": 1, "object": "chat.completion", "model": model + "-served",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}],
        })

    def transport(_url, *, async_mode=False):
        client = httpx.AsyncClient if async_mode else httpx.Client
        return {"http_client": client(transport=httpx.MockTransport(send))}

    monkeypatch.setattr(aux, "_openai_http_client_kwargs", transport)
    fallbacks = []
    for name in ("_try_main_agent_model_fallback", "_try_main_fallback_chain", "_try_payment_fallback"):
        spy = Mock(wraps=getattr(aux, name))
        monkeypatch.setattr(aux, name, spy)
        fallbacks.append(spy)

    def configure(**policy):
        config.atomic_config_write(home / "config.yaml", {
            "plugins": {"enabled": ["probe"]},
            "model": {"provider": "custom:chat", "default": "conversation"},
            "fallback_providers": [_SPARE],
            "providers": {name: {"base_url": f"http://127.0.0.1:{port}/v1"}
                          for port, name in enumerate(("chat", "pinned", "spare"), 9001)},
            "auxiliary": {"transient_retries": 0, _TASK: {
                "provider": "custom:pinned", "model": "primary", **policy}},
        })
        return PluginLlm(plugin_id="probe")

    yield configure, faults, seen, fallbacks
    aux.shutdown_cached_clients()
    aux._reset_aux_unhealthy_cache()
    plugins._reset_plugin_managers_for_tests()


@pytest.mark.parametrize("fault, error", [(429, openai.RateLimitError), ("timeout", openai.APITimeoutError)])
def test_strict_plugin_task_surfaces_primary_failure_without_main_fallback(routes, fault, error):
    configure, faults, seen, fallbacks = routes
    llm = configure(allow_main_fallback=False)
    faults["primary"] = fault
    with pytest.raises(error):
        llm.complete_structured(**_STRUCTURED)
    assert set(seen) == {"primary"}  # same-provider retries are allowed
    for fallback in fallbacks:
        fallback.assert_not_called()


@pytest.mark.parametrize("policy", [{}, {"allow_main_fallback": True}])
def test_default_main_fallback_reports_the_serving_route(routes, policy):
    configure, faults, seen, fallbacks = routes
    llm = configure(**policy)
    faults["primary"] = 429
    result = llm.complete(_MESSAGES, task=_TASK)
    assert set(seen[:-1]) == {"primary"} and seen[-1] == "conversation"
    fallbacks[0].assert_called_once()
    assert (result.provider, result.model, result.fallback_used) == ("custom:chat", "conversation-served", True)


@pytest.mark.asyncio
async def test_strict_task_reports_primary_and_explicit_chain_then_stops_after_quarantine(routes):
    configure, faults, seen, fallbacks = routes
    llm = configure(allow_main_fallback=False, fallback_chain=[_SPARE])
    primary = llm.complete_structured(**_STRUCTURED)
    faults["primary"] = 429
    backup = await llm.acomplete_structured(**_STRUCTURED)
    faults["backup"] = 429
    with pytest.raises(openai.RateLimitError, match="primary rate limit"):
        await llm.acomplete(_MESSAGES, task=_TASK)
    assert [model for model, _ in groupby(seen)] == ["primary", "backup", "primary", "backup"]
    for fallback in fallbacks:
        fallback.assert_not_called()
    assert primary.parsed == backup.parsed == {}
    assert (primary.provider, primary.model, primary.fallback_used) == ("custom:pinned", "primary-served", False)
    assert (backup.provider, backup.model, backup.fallback_used) == ("custom:spare", "backup-served", True)


def test_strict_auto_task_cannot_reuse_a_cached_main_fallback(routes, monkeypatch):
    configure, _, seen, fallbacks = routes
    llm = configure(provider="auto", model="")
    monkeypatch.setattr(aux, "_try_main_provider_route", lambda *args: None)
    assert llm.complete(_MESSAGES, task=_TASK).model == "backup-served"
    fallbacks[1].assert_called_once()
    fallbacks[1].reset_mock()
    config.set_config_value(f"auxiliary.{_TASK}.allow_main_fallback", "false")
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    assert seen == ["backup"]
    for fallback in fallbacks:
        fallback.assert_not_called()


def test_strict_auto_uses_only_explicit_chain_when_main_is_unavailable(routes, monkeypatch):
    configure, _, seen, fallbacks = routes
    llm = configure(provider="auto", model="", allow_main_fallback=False, fallback_chain=[_SPARE])
    monkeypatch.setattr(aux, "_try_main_provider_route", lambda *args: None)
    result = llm.complete_structured(**_STRUCTURED)
    assert seen == ["backup"]
    assert (result.provider, result.model, result.fallback_used) == ("custom:spare", "backup-served", True)
    configure(provider="auto", model="", allow_main_fallback=False, fallback_chain=[])
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete_structured(**_STRUCTURED)
    assert seen == ["backup"]  # the cached spare is no longer an allowed route
    for fallback in fallbacks:
        fallback.assert_not_called()


def test_strict_auto_can_use_main_as_primary_but_never_its_fallbacks(routes):
    configure, faults, seen, fallbacks = routes
    llm = configure(provider="auto", model="", allow_main_fallback=False)
    faults["conversation"] = 429
    with pytest.raises(openai.RateLimitError, match="conversation rate limit"):
        llm.complete_structured(**_STRUCTURED)
    assert set(seen) == {"conversation"}
    for fallback in fallbacks:
        fallback.assert_not_called()


@pytest.mark.parametrize("alias", ["main", "auto", "custom", "custom:auto", "custom:main", "CuStOm: MAIN "])
def test_strict_chain_skips_implicit_destinations(routes, alias, monkeypatch):
    configure, faults, seen, _ = routes
    llm = configure(allow_main_fallback=False,
                    fallback_chain=[{"provider": alias, "model": "conversation"}, _SPARE])
    discover = Mock(return_value=(None, None))
    monkeypatch.setattr(aux, "_resolve_api_key_provider", discover)
    faults["primary"] = 429
    result = llm.complete_structured(**_STRUCTURED)
    assert (result.provider, result.model, result.fallback_used) == ("custom:spare", "backup-served", True)
    assert "conversation" not in seen
    discover.assert_not_called()


@pytest.mark.parametrize("name", ["auto", "main"])
def test_strict_chain_honors_explicit_named_custom_destination(routes, name):
    configure, faults, seen, _ = routes
    provider = f"custom:{name}"
    llm = configure(allow_main_fallback=False, fallback_chain=[{"provider": provider, "model": "backup"}])
    saved = config.read_raw_config()
    saved["providers"][name] = {"base_url": "http://127.0.0.1:9003/v1"}
    config.atomic_config_write(config.get_config_path(), saved)
    faults["primary"] = 429
    result = llm.complete_structured(**_STRUCTURED)
    assert (result.provider, result.model, result.fallback_used) == (provider, "backup-served", True)
    assert set(seen[:-1]) == {"primary"} and seen[-1] == "backup"


def test_strict_bare_custom_cannot_borrow_cached_or_discovered_endpoint(routes, monkeypatch):
    configure, _, seen, _ = routes
    monkeypatch.setattr(aux, "_try_custom_endpoint", lambda: (None, None))
    named_fallback = Mock(wraps=aux._resolve_main_named_custom_fallback)
    monkeypatch.setattr(aux, "_resolve_main_named_custom_fallback", named_fallback)
    discover = Mock(side_effect=lambda: aux.resolve_provider_client("custom:pinned", "primary"))
    monkeypatch.setattr(aux, "_resolve_api_key_provider", discover)

    # P-236: when main is custom:<slug> and allow_main_fallback is enabled, bare "custom"
    # resolves the named main custom provider before falling back to API-key discovery.
    llm = configure(provider="custom", model="")
    assert llm.complete(_MESSAGES, task=_TASK).model == "conversation-served"
    named_fallback.assert_called_once()
    discover.assert_not_called()

    # allow_main_fallback=False must block both cached reuse and P-236 named-main borrowing,
    # as well as API-key discovery.
    configure(provider="custom", model="", allow_main_fallback=False)
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    aux.shutdown_cached_clients()
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    named_fallback.assert_called_once()
    discover.assert_not_called()
    assert seen == ["conversation"]

    # When main is not a named custom provider, allow_main_fallback=True falls through to
    # _resolve_api_key_provider discovery; allow_main_fallback=False blocks cached + fresh discovery.
    def set_non_named_main(**policy):
        res = configure(provider="custom", **policy)
        saved = config.read_raw_config()
        saved["model"]["provider"] = "openrouter"
        config.atomic_config_write(config.get_config_path(), saved)
        return res

    llm = set_non_named_main(allow_main_fallback=True)
    assert llm.complete(_MESSAGES, task=_TASK).model == "primary-served"
    discover.assert_called_once()
    set_non_named_main(allow_main_fallback=False)
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    aux.shutdown_cached_clients()
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    discover.assert_called_once()
    assert seen == ["conversation", "primary"]

    # An explicit base_url binds the custom endpoint and remains allowed under strict mode.
    configure(provider="custom", allow_main_fallback=False, base_url="http://127.0.0.1:9002/v1")
    assert llm.complete(_MESSAGES, task=_TASK).model == "primary-served"


def test_strict_task_does_not_enter_auto_rescue_when_pinned_client_is_unavailable(routes, monkeypatch):
    configure, _, seen, fallbacks = routes
    llm = configure(provider="openrouter", allow_main_fallback=False)
    monkeypatch.setattr(aux, "_try_openrouter", lambda **kw: (None, None))
    with pytest.raises(aux.AuxiliaryClientUnavailable):
        llm.complete(_MESSAGES, task=_TASK)
    assert not seen
    # An "auto" entry would silently reopen main selection. Only the concrete spare is allowed.
    configure(provider="openrouter", allow_main_fallback=False,
              fallback_chain=[{"provider": "auto", "model": "conversation"}, _SPARE])
    result = llm.complete_structured(**_STRUCTURED)
    assert seen == ["backup"]
    assert (result.provider, result.model, result.fallback_used) == ("custom:spare", "backup-served", True)
    for fallback in fallbacks:
        fallback.assert_not_called()
