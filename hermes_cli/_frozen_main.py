"""[CN-fork] P-119: the script PyInstaller freezes (``release-runtime.yml``), instead of ``hermes_cli/main.py``.

A helper started as ``sys.executable -m/-I/-c ...`` lands here. ``dispatch`` runs or refuses it before the CLI's first
boot step; read as CLI arguments it would boot again and start the same helper without end.
"""
from hermes_cli import _frozen_entry

if __name__ == "__main__":
    _frozen_entry.dispatch()
    from hermes_cli.main import main
    main()
