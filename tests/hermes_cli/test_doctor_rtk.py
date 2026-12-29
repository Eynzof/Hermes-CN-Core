"""Regression for #96: doctor reports a missing (optional) RTK binary with the PM
install command instead of silently leaving token-kill rewriting off."""

import io
import contextlib


def test_git_and_rg_check_names_the_rtk_install_command(monkeypatch):
    from hermes_cli import doctor_tools

    monkeypatch.setattr(doctor_tools, "_doctor_tool", lambda name: (f"/usr/bin/{name}", "1.0"))
    monkeypatch.setattr("tools.rtk_provision._find_rtk", lambda: None)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        doctor_tools._check_git_and_rg(False)
    out = buf.getvalue()

    assert "rtk" in out.lower()
    assert "hermes pm install rtk" in out


def test_git_and_rg_check_reports_rtk_when_present(monkeypatch):
    from hermes_cli import doctor_tools

    monkeypatch.setattr(doctor_tools, "_doctor_tool", lambda name: (f"/usr/bin/{name}", "1.0"))
    monkeypatch.setattr("tools.rtk_provision._find_rtk", lambda: "/usr/bin/rtk")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        doctor_tools._check_git_and_rg(False)
    out = buf.getvalue()

    assert "rtk" in out.lower()
    assert "hermes pm install rtk" not in out