"""CLI subcommand parser builders for ``hermes <subcommand>``.

Each group owns a ``build_<group>_parser(subparsers, ...)`` in its own module; ``main()``
calls them. ``cmd_*`` handlers are dependency-injected so no module imports ``main``
(cycle avoidance). Shared parser helpers live in ``_shared.py``.
"""
from __future__ import annotations


def register_standalone_subcommands(subparsers) -> None:
    """Attach zero-dependency CLI subcommand parsers onto *subparsers*."""
    from hermes_cli.subcommands.artifact import build_artifact_parser
    from hermes_cli.subcommands.clipboard import build_clipboard_parser
    from hermes_cli.subcommands.curator import build_curator_parser
    from hermes_cli.subcommands.journey import build_journey_parser
    from hermes_cli.subcommands.pets import build_pets_parser

    for builder in (
        build_artifact_parser,
        build_curator_parser,
        build_pets_parser,
        build_clipboard_parser,
        build_journey_parser,
    ):
        builder(subparsers)

