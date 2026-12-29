"""Regression for #195 (CN fork P-079): the ``desktop_ui`` toolset is opt-in on
a desktop-sourced (``gui``) gateway policy, behind ``HERMES_DESKTOP_UI_TOOLS``.

The CN desktop answers none of the ``desktop_ui`` bridge requests, so the tools
were offered to the model with no client able to serve them.
"""


def _policy(tmp_path):
    from gateway.session_policy import build_policy

    return build_policy(
        {"source": "gui", "cwd": str(tmp_path), "model": "m"}, {}
    )


def test_gui_policy_has_no_desktop_ui_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_DESKTOP_UI_TOOLS", raising=False)
    surface = _policy(tmp_path).toolsets
    assert "desktop_ui" not in surface
    assert "project" in surface


def test_gui_policy_keeps_desktop_ui_when_the_client_opts_in(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP_UI_TOOLS", "1")
    assert "desktop_ui" in _policy(tmp_path).toolsets