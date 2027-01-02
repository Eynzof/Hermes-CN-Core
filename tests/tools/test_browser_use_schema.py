"""Visual schema overrides, workflow digests, local param orthogonality and rewrites."""

from __future__ import annotations

import pytest

import model_tools
from tools import browser_use_cli as bu
from tools.tool_search_catalog import _short_desc


EXPECTED_VISUAL_PROPS = {"goal", "readback", "save", "save_requested", "todo", "final_result"}

EXACT_DIGEST_VISUAL = (
    "\n\nWORKFLOW (visual): One call runs one Python program, then the host returns ONE fresh viewport screenshot. "
    "Coordinates are pixels of that image. Use page.* (page.help() lists calls; page.help('click') shows one). "
    "Call page.checkpoint() after navigation, scroll, pickers or search results before reusing coordinates. "
    "Failures stop the batch and keep completed actions: never replay an uncertain action. "
    "Pass readback only for values verified in the PREVIOUS screenshot. "
    "Pass save=True only for a requested save batch, then end and do not reopen the draft. "
    "Report completion with code='' and final_result={'status':'completed'|'partial'|'blocked'} on browser_exec (not a separate tool)."
)

EXACT_DIGEST_TEXT = (
    "\n\nWORKFLOW: Automatic viewport screenshots are not available on this route. "
    "Work text-first inside code with page.* helpers, page_info(), js(), inspect_compact() and locators; "
    "readback entries must come from values already seen in prior tool results, never planned inputs. "
    "Pass save=True only for a requested save. "
    "To report completion pass code='' and final_result={'status':...} to browser_exec (not a separate tool)."
)


@pytest.fixture
def clear_tool_cache():
    model_tools._clear_tool_defs_cache()
    yield
    model_tools._clear_tool_defs_cache()


def test_classic_overrides_byte_identical_with_and_without_local(monkeypatch):
    monkeypatch.setattr(bu, "_read_browser_cfg", dict)
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)
    monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: True)
    monkeypatch.setattr("tools.browser_lightpanda.lightpanda_engine_status", lambda: (False, ""))
    ov = bu._dynamic_schema_overrides()
    assert set(ov) == {"description"}
    assert ov["description"] == bu._description_header() + bu._HELPERS_DIGEST

    monkeypatch.setattr(bu, "_real_profile_consented", lambda: True)
    ov2 = bu._dynamic_schema_overrides()
    assert set(ov2) == {"description", "parameters"}
    assert set(ov2["parameters"]["properties"]) == {"code", "session", "timeout_s", "local"}
    assert ov2["parameters"]["required"] == ["code"]


def test_visual_schema_local_orthogonality_and_digests(monkeypatch, clear_tool_cache):
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
    monkeypatch.setattr("tools.browser_lightpanda.lightpanda_engine_status", lambda: (False, ""))

    for consent in (False, True):
        monkeypatch.setattr(bu, "_real_profile_consented", lambda c=consent: c)
        monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: True)
        ov = bu._dynamic_schema_overrides()
        assert ov["description"].startswith(bu._HEADER_BASE)
        assert ov["description"].endswith(bu._HELPERS_DIGEST)
        assert EXACT_DIGEST_VISUAL in ov["description"]
        assert len(ov["description"]) - len(bu._description_header()) - len(bu._HELPERS_DIGEST) <= 700
        assert len(EXACT_DIGEST_VISUAL) <= 700
        assert "WORKFLOW" in ov["description"]
        assert "call final_result" not in ov["description"]
        assert "vision_analyze" not in ov["description"]

        props = ov["parameters"]["properties"]
        assert ov["parameters"]["required"] == ["code"]
        assert EXPECTED_VISUAL_PROPS.issubset(set(props))
        assert ("local" in props) is consent
        for forbidden in ("language", "interface", "strict_visual", "ref", "selector"):
            assert forbidden not in props

        rb = props["readback"]
        assert rb["type"] == "object" and "additionalProperties" in rb
        fr = props["final_result"]
        assert fr["additionalProperties"] is False and fr["required"] == ["status"]
        assert set(fr["properties"]["status"]["enum"]) == {"completed", "partial", "blocked"}

    # Static schema untouched
    assert set(bu.BROWSER_EXEC_SCHEMA["parameters"]["properties"]) == {"code", "session", "timeout_s"}
    assert bu.BROWSER_EXEC_SCHEMA["parameters"]["required"] == ["code"]

    # Catalog summary line unchanged from classic
    classic_desc = bu._HEADER_BASE + bu._HELPERS_DIGEST
    assert _short_desc(ov["description"]) == _short_desc(classic_desc)


def test_visual_text_and_lightpanda_headers_use_text_digest(monkeypatch):
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)
    # Non-native header
    monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: False)
    monkeypatch.setattr("tools.browser_lightpanda.lightpanda_engine_status", lambda: (False, ""))
    ov = bu._dynamic_schema_overrides()
    assert EXACT_DIGEST_TEXT in ov["description"]
    assert len(EXACT_DIGEST_TEXT) <= 700
    for bad in ("vision_analyze", "cannot view images", "described below", "call final_result"):
        assert bad not in ov["description"]

    # Lightpanda header
    monkeypatch.setattr("tools.browser_lightpanda.lightpanda_engine_status", lambda: (True, ""))
    ov2 = bu._dynamic_schema_overrides()
    assert EXACT_DIGEST_TEXT in ov2["description"]
    for bad in ("vision_analyze", "cannot view images", "described below", "call final_result"):
        assert bad not in ov2["description"]


def test_model_tools_rewriters_compose_with_visual(monkeypatch, clear_tool_cache):
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {"workflow": {"mode": "visual"}})
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)
    monkeypatch.setattr("tools.vision_tools._should_use_native_vision_fast_path", lambda: False)
    monkeypatch.setattr("tools.browser_lightpanda.lightpanda_engine_status", lambda: (False, ""))

    td = {"type": "function", "function": {"name": "browser_exec", **bu._dynamic_schema_overrides()}}
    # No terminal -> dropped
    assert model_tools._rewrite_browser_exec(td, {"browser_exec"}) is None
    # Terminal present -> kept; vision hint added only when vision_analyze available; vault note last.
    chain = model_tools._DYNAMIC_SCHEMA_REWRITERS["browser_exec"]
    out = chain(td, {"browser_exec", "terminal"})
    assert out is not None and bu._HELPERS_DIGEST in out["function"]["description"]

    out_vis = chain(td, {"browser_exec", "terminal", "vision_analyze"})
    assert "vision_analyze" in out_vis["function"]["description"]
    assert "To inspect one" in out_vis["function"]["description"]

    out_vault = chain(td, {"browser_exec", "terminal", "browser_vault"})
    vdesc = out_vault["function"]["description"]
    assert model_tools._VAULT_NO_PASSWORD_NOTE in vdesc
    assert bu._HELPERS_DIGEST in vdesc
    assert vdesc.index(model_tools._VAULT_NO_PASSWORD_NOTE) > vdesc.index(bu._HELPERS_DIGEST)


def test_workflow_config_values_only_apply_in_visual_mode(monkeypatch):
    # Even if upload_ledger/guard set true, classic mode must not change schema.
    monkeypatch.setattr(bu, "_read_browser_cfg", lambda: {
        "workflow": {"mode": "classic", "upload_ledger": True, "connection_guard": True,
                     "guard": {"forbidden_labels": ["submit"], "preserve_prefilled": True}},
    })
    monkeypatch.setattr(bu, "_real_profile_consented", lambda: False)
    ov = bu._dynamic_schema_overrides()
    assert "WORKFLOW" not in ov["description"]
    assert "parameters" not in ov
