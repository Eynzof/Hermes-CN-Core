"""Hardline detection must not false-positive on a script that deletes a variable path.

A multi-line shell script that creates a temp directory in a variable and later runs
``rm -rf "$base"`` is an ordinary cleanup pattern; only a literal root/home/system path is
hardline (never bypassable). The destructive recursive delete still needs normal approval.
"""

from __future__ import annotations

from tools.approval_detection import detect_dangerous_command, detect_hardline_command


def test_multiline_rm_rf_variable_cleanup_is_not_hardline() -> None:
    scripts = (
        'base="$(mktemp -d)"\necho hi > "$base/x"\nrm -rf "$base"',
        "set -e\nbase=$(mktemp -d \"$PWD/t.XXXX\")\ntrap 'rm -rf \"$base\"' EXIT\nrm -rf \"$base\"",
        'scratch="$(mktemp -d)"\ncp a "$scratch/a"\nrm -rf "$scratch"',
        'base=/tmp/foo\nrm -rf "$base"',
        'rm -rf "$base"',
        'rm -rf "${base}"',
        'rm -rf "$base/"',
    )
    for script in scripts:
        assert detect_hardline_command(script) == (False, None), script
        assert detect_dangerous_command(script)[0] is True, script


def test_literal_root_and_home_deletes_remain_hardline() -> None:
    assert detect_hardline_command("rm -rf /")[0] is True
    assert detect_hardline_command('rm -rf "$HOME"')[0] is True
    assert detect_hardline_command("rm -rf ~/")[0] is True
