"""Tests for the hidden internal worker subcommands (frozen portable runtime).

The PyInstaller-frozen CN portable runtime has no standalone ``python.exe`` —
``sys.executable`` IS the Hermes CLI binary.  tui_gateway workers and the
gateway restart/update helpers are therefore dispatched through hidden CLI
subcommands (``__slash-worker``, ``__compute-host``, ``__gateway-restart-watch``,
``__update-gateway-helper``) instead of ``python -m <module>`` / ``-c`` spawns.

These tests assert the subcommands exist on the real parser and that the
``_BUILTIN_SUBCOMMANDS`` fast-path knows about them (so plugin discovery is
skipped).
"""

import importlib

import pytest


@pytest.fixture
def hermes_main():
    return importlib.import_module("hermes_cli.main")


@pytest.fixture
def subparsers():
    from hermes_cli._parser import build_top_level_parser

    _parser, subparsers, _chat_parser = build_top_level_parser()
    hermes_main = importlib.import_module("hermes_cli.main")
    hermes_main._register_internal_worker_subcommands(subparsers)
    return subparsers


def test_hidden_internal_subcommands_registered(subparsers):
    choices = set(subparsers.choices.keys())
    for name in (
        "__run-script",
        "__slash-worker",
        "__compute-host",
        "__gateway-restart-watch",
        "__update-gateway-helper",
    ):
        assert name in choices, f"missing hidden subcommand {name!r}"


def test_hidden_internal_subcommands_in_builtin_fast_path(hermes_main):
    for name in (
        "__run-script",
        "__slash-worker",
        "__compute-host",
        "__gateway-restart-watch",
        "__update-gateway-helper",
    ):
        assert name in hermes_main._BUILTIN_SUBCOMMANDS, (
            f"{name!r} must be in _BUILTIN_SUBCOMMANDS so the plugin-discovery "
            "fast path does not run for it"
        )


def test_slash_worker_subcommand_parses_args(subparsers):
    p = subparsers.choices["__slash-worker"]
    args = p.parse_args([
        "--session-key", "k1", "--model", "m1",
        "--provider", "moa", "--base-url", "https://example.invalid/v1",
    ])
    assert args.session_key == "k1"
    assert args.model == "m1"
    assert args.provider == "moa"
    assert args.base_url == "https://example.invalid/v1"


def test_slash_worker_subcommand_forwards_live_provider_context(subparsers, monkeypatch):
    import sys

    seen = []
    monkeypatch.setattr("tui_gateway.slash_worker.main", lambda: seen.append(list(sys.argv)))
    args = subparsers.choices["__slash-worker"].parse_args([
        "--session-key", "k1", "--model", "m1",
        "--provider", "moa", "--base-url", "https://example.invalid/v1",
    ])

    args.func(args)

    assert seen == [[
        "tui_gateway.slash_worker", "--session-key", "k1", "--model", "m1",
        "--provider", "moa", "--base-url", "https://example.invalid/v1",
    ]]


def test_gateway_restart_watch_parses_remainder(subparsers):
    p = subparsers.choices["__gateway-restart-watch"]
    args = p.parse_args(["--deadline", "5", "1234", "--", "gateway", "run"])
    assert args.pid == "1234"
    assert args.deadline == "5"
    assert args.cmd == ["gateway", "run"]


def test_update_gateway_helper_parses_remainder(subparsers):
    p = subparsers.choices["__update-gateway-helper"]
    args = p.parse_args(
        ["/tmp/out.txt", "/tmp/exit.txt", "--", "hermes", "update", "--gateway"]
    )
    assert args.output_path == "/tmp/out.txt"
    assert args.exit_code_path == "/tmp/exit.txt"
    assert args.cmd == ["hermes", "update", "--gateway"]


def test_run_script_subcommand_parses_script_and_remainder(subparsers):
    p = subparsers.choices["__run-script"]
    args = p.parse_args(["C:\\jobs\\hello.py", "--flag", "value"])
    assert args.script == "C:\\jobs\\hello.py"
    assert args.script_args == ["--flag", "value"]


def test_run_script_subcommand_runs_the_script_as_main(subparsers, tmp_path):
    script = tmp_path / "echo_args.py"
    argv_dump = tmp_path / "argv.json"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_dump)!r}).write_text(json.dumps([sys.argv[0], *sys.argv[1:]]), encoding='utf-8')\n"
        "print('RAN_AS_MAIN' if __name__ == '__main__' else 'WRONG')\n",
        encoding="utf-8",
    )
    args = subparsers.choices["__run-script"].parse_args([str(script), "one", "two"])
    args.func(args)
    import json
    assert json.loads(argv_dump.read_text(encoding="utf-8")) == [str(script.resolve()), "one", "two"]
