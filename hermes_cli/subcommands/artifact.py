"""``hermes artifact`` subcommand parser."""

from __future__ import annotations


def build_artifact_parser(subparsers) -> None:
    """Attach the ``artifact`` subcommand to ``subparsers``."""
    artifact_parser = subparsers.add_parser(
        "artifact",
        help="Publish, edit, list, and read versioned artifacts in the artifact library",
        description=(
            "Manage immutable, versioned artifacts (HTML pages, Markdown docs, "
            "slides, SVG graphics, code, and asset bundles) stored under the active profile."
        ),
    )
    from hermes_cli.artifact_cmd import artifact_command, register_cli

    register_cli(artifact_parser)
    artifact_parser.set_defaults(func=artifact_command)
