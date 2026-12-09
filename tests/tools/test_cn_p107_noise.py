"""[CN-fork] P-107: log noise found by the desktop self-audit (v0.23.6 port).

The memory "Missing action" message, the skill_manage description limit and the
Copilot degraded-token warning are upstream-equivalent or gone in v0.23.6 (#64291,
``_skill_manage_description``; the Copilot warning no longer exists), so only the
image-routing and ws parts are carried.
"""

import logging
from unittest.mock import patch


def _caps_patches():
    class Caps:
        supports_vision = True
        supports_tools = True

    return (
        patch("agent.models_dev.get_model_capabilities", return_value=Caps()),
        patch("hermes_cli.model_normalize.detect_vendor", return_value="anthropic"),
    )


def test_first_party_fallback_listed_model_is_info_not_unlisted(caplog):
    from agent import image_routing

    cfg = {"providers": {"custom:www-micuapi-ai": {"models": {"claude-opus-5-5": {"supports_tools": True}}}}}
    image_routing._first_party_fallback_warned.clear()
    a, b = _caps_patches()
    with a, b, caplog.at_level(logging.INFO, logger="agent.image_routing"):
        assert image_routing._first_party_capabilities("custom:www-micuapi-ai", "claude-opus-5-5", cfg) is not None
    recs = [r for r in caplog.records if "catalog entry" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert "not listed" not in recs[0].getMessage()
    assert "supports_vision" in recs[0].getMessage()


def test_first_party_fallback_unlisted_model_still_warns(caplog):
    from agent import image_routing

    image_routing._first_party_fallback_warned.clear()
    a, b = _caps_patches()
    with a, b, caplog.at_level(logging.INFO, logger="agent.image_routing"):
        image_routing._first_party_capabilities("micu", "claude-opus-5-5", {"providers": {"micu": {"models": {}}}})
    recs = [r for r in caplog.records if "catalog entry" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert "not listed" in recs[0].getMessage()


def test_probe_passes_cfg_through():
    from agent import image_routing

    with patch.object(image_routing, "_first_party_capabilities", return_value=None) as fp:
        image_routing._probe_first_party("micu", "m", {"x": 1})
    fp.assert_called_once_with("micu", "m", {"x": 1})


def test_ws_ready_send_failure_is_not_error_level():
    import inspect
    from tui_gateway import ws

    src = inspect.getsource(ws)
    assert 'ws ready frame send failed' not in src
    assert "ws ready frame not delivered" in src
