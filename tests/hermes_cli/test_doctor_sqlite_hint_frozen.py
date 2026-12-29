"""Regression for #185: in the frozen/portable desktop runtime the SQLite
upgrade hint must not tell the user to run ``hermes update`` (the frozen runtime
refuses it) — the desktop app owns the runtime update."""


def test_frozen_runtime_hint_points_at_the_desktop_updater(monkeypatch):
    from tools import runtime_compat
    from hermes_cli import doctor_platform

    monkeypatch.setattr(runtime_compat, "is_frozen_runtime", lambda: True)
    hint = doctor_platform._sqlite_upgrade_hint()
    assert "Check for updates" in hint
    assert "`hermes update`" not in hint


def test_non_frozen_apt_hint_keeps_the_external_update_command(monkeypatch):
    from tools import runtime_compat
    from hermes_cli import doctor_platform

    monkeypatch.setattr(runtime_compat, "is_frozen_runtime", lambda: False)
    hint = doctor_platform._sqlite_upgrade_hint("apt")
    # The "apt" install method is Termux APT by contract (config.py).
    assert "pkg upgrade hermes-agent" in hint
    assert "hermes update" not in hint