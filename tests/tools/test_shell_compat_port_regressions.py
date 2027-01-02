"""Regressions for the ported Windows Git Bash compatibility rules.

``tools.environments.shell_compat`` was re-ported from the newer shell_compat kernel.
These tests pin the rules that port added or fixed, through the same pipeline the Bash
tool runs on Windows: the ungated kernel (``shell_compat.bash_core.fix_bash_command``)
followed by the Windows-only post-passes
(``shell_compat.post_passes.windows_post_passes(platform="win32")``).  The public
``tools.environments.bash_fix.fix_bash_command`` adds the ``sys.platform == "win32"``
gate around exactly that pipeline; the gate itself is covered by the host-native test
at the end.

Pure Python, no subprocess.
"""

from __future__ import annotations

import pytest

from tools.environments.shell_compat.bash_core import BashFix
from tools.environments.shell_compat.bash_core import fix_bash_command as _kernel_fix
from tools.environments.shell_compat.post_passes import windows_post_passes


def _fix(command: str) -> BashFix:
    """The Windows pipeline (ungated kernel + Windows post-passes) on any host."""
    return windows_post_passes(_kernel_fix(command), platform="win32")


# ── doubled-slash flag repair (``msiexec //a`` -> ``msiexec /a``) ─────────────


class TestDoubledSlashFlagRepair:
    @pytest.mark.parametrize(
        ("source", "expected", "fixes"),
        [
            ("msiexec //a pkg.msi //qb", "msiexec /a pkg.msi /qb", ("//a", "//qb")),
            ("cmd //c dir", "cmd /c dir", ("//c",)),
            ("MSIEXEC //A x.msi", "MSIEXEC /A x.msi", ("//A",)),
            ("echo $(msiexec //a x.msi)", "echo $(msiexec /a x.msi)", ("//a",)),
        ],
    )
    def test_doubled_slash_flag_rewritten(self, source: str, expected: str, fixes: tuple[str, ...]) -> None:
        result = _fix(source)
        assert result.command == expected
        assert result.native_flag_fixes == fixes
        assert result.changed

    def test_keyword_wrapped_command_word(self) -> None:
        result = _fix("if msiexec //a x.msi; then echo y; fi")
        assert "msiexec /a x.msi" in result.command
        assert result.native_flag_fixes == ("//a",)

    def test_full_path_and_exe_suffix_command_word_resolve_to_the_tool_stem(self) -> None:
        result = _fix(r"C:\Windows\System32\msiexec.exe //a x.msi")
        assert result.native_flag_fixes == ("//a",)
        assert result.command.rstrip().endswith(" /a x.msi")
        assert result.command.rstrip().split(" ")[0].lower().endswith("msiexec.exe")

    def test_unc_path_command_word_resolves_to_the_tool_stem(self) -> None:
        result = _fix(r"\\server\share\msiexec.exe //a x.msi")
        assert result.native_flag_fixes == ("//a",)
        assert result.command.rstrip().endswith(" /a x.msi")
        assert result.command.rstrip().split(" ")[0].lower().endswith("msiexec.exe")

    @pytest.mark.parametrize(
        "command",
        [
            "msiexec /a pkg.msi /qb",           # already single-slash: no-op
            "robocopy //server/share //server/dst /e",  # UNC-looking, not a switch
            "sed 's,a//,x' file",                # POSIX tool data
            "msiexec '//a' x.msi",               # quoted spelling passes through
            "declare -a x=(msiexec //a)",        # array literal is data
        ],
    )
    def test_non_switch_spellings_pass_through_unchanged(self, command: str) -> None:
        assert _fix(command) == BashFix(command)


# ── ``cmd /c`` command-string quoting repair (one bash word -> cmd words) ─────


class TestCmdCommandStringRepair:
    def test_one_quoted_word_with_escaped_quotes_is_resplit_into_cmd_words(self) -> None:
        source = r'cmd /c "\"tools\build.bat\" arg -Out=\"build\out.txt\""'
        result = _fix(source)
        assert result.command == 'cmd /c "tools\\build.bat" arg -Out="build\\out.txt"'
        assert result.cmd_command_string_fixes == ("tools\\build.bat",)
        assert result.changed

    def test_doubled_slash_runs_first_so_the_resplit_sees_the_cmd_switch(self) -> None:
        source = r'cmd //c "\"D:\Epic Games\Build.bat\" Editor -Project=\"D:\x.uproject\""'
        result = _fix(source)
        assert result.command == 'cmd /c call "D:\\Epic Games\\Build.bat" Editor -Project="D:\\x.uproject"'
        assert result.native_flag_fixes == ("//c",)
        assert result.cmd_command_string_fixes == ("D:\\Epic Games\\Build.bat",)


# ── ``cmd /c`` script path repair (``cmd /c tools/build.bat``) ────────────────


class TestCmdScriptPathRepair:
    @pytest.mark.parametrize(
        ("source", "expected", "fixes"),
        [
            ("cmd /c tools/build.bat dxc", 'cmd /c "tools\\build.bat" dxc', ("tools/build.bat",)),
            ("cmd //c tools/build.bat", 'cmd /c "tools\\build.bat"', ("tools/build.bat",)),
            ("cmd /c call tools/run.cmd", 'cmd /c call "tools\\run.cmd"', ("tools/run.cmd",)),
            ('cmd /c "./tools/build.bat" dxc', 'cmd /c ".\\tools\\build.bat" dxc', ('"./tools/build.bat"',)),
        ],
    )
    def test_cmd_script_relative_path_is_requoted(self, source: str, expected: str, fixes: tuple[str, ...]) -> None:
        result = _fix(source)
        assert result.command == expected
        assert result.cmd_path_fixes == fixes
        assert result.changed

    def test_windows_spelling_is_requoted_and_the_stale_path_note_is_dropped(self) -> None:
        result = _fix(r"cmd.exe /c .\tools\g.bat dxc")
        assert result.command == 'cmd.exe /c ".\\tools\\g.bat" dxc'
        assert result.cmd_path_fixes == ("./tools/g.bat",)
        assert result.path_changes == ()

    @pytest.mark.parametrize(
        "command",
        [
            "cmd /c echo a/b",             # builtin operand is data
            "echo cmd /c tools/build.bat",  # cmd is an argument, not the command word
            "cmd /?",                       # a switch, not a path
            "cmd /c C:/dev/x/y.bat",       # drive-absolute path: cmd.exe resolves it
        ],
    )
    def test_non_path_words_pass_through_unchanged(self, command: str) -> None:
        assert _fix(command) == BashFix(command)


# ── nested-shell rewriting (``bash -c '...'``, wsl, busybox) ──────────────────


class TestNestedShellRepair:
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("bash -c 'cmd.exe /c tools/build.bat dxc'", 'bash -c \'cmd.exe /c "tools\\build.bat" dxc\''),
            ("bash -c 'msiexec //a pkg.msi'", "bash -c 'msiexec /a pkg.msi'"),
            ("bash -c 'cmd //c dir /b bin\\'", 'bash -c \'cmd /c dir /b "bin"\''),
            ("bash -c 'echo hi > nul'", "bash -c 'echo hi > /dev/null'"),
            ("wsl.exe bash -c 'cmd.exe /c dir /b bin\\'", 'wsl.exe bash -c \'cmd.exe /c dir /b "bin"\''),
            ("busybox sh -c 'cmd.exe /c dir /b bin\\'", 'busybox sh -c \'cmd.exe /c dir /b "bin"\''),
        ],
    )
    def test_embedded_script_is_repaired_in_place(self, source: str, expected: str) -> None:
        result = _fix(source)
        assert result.command == expected
        assert result.changed

    def test_nested_repair_is_idempotent(self) -> None:
        once = _fix("bash -c 'cmd //c dir /b bin\\'").command
        assert _fix(once).command == once


# ── lexer: ``${x}`` / ``$(( ))`` must not swallow the following word ──────────


class TestLexerExpansionBoundaries:
    @pytest.mark.parametrize(
        ("source", "expected_words"),
        [
            ("echo ${x} y", ["echo", "${x}", "y"]),
            ("echo ${x}${y} z", ["echo", "${x}${y}", "z"]),
            ("echo $((1+2)) y", ["echo", "$((1+2))", "y"]),
            ("echo ${x}/y z", ["echo", "${x}/y", "z"]),
        ],
    )
    def test_expansion_does_not_swallow_following_word(self, source: str, expected_words: list[str]) -> None:
        from tools.environments.shell_compat.lexer import TokenKind, lex

        words = [source[t.span.start : t.span.end] for t in lex(source).tokens if t.kind is TokenKind.WORD]
        assert words == expected_words

    @pytest.mark.parametrize("source", ["echo ${x} # c", "echo $((1+2)) # c", "echo ${x} ; # c"])
    def test_comment_after_expansion_is_a_comment(self, source: str) -> None:
        from tools.environments.shell_compat.lexer import TokenKind, lex

        comments = [source[t.span.start : t.span.end] for t in lex(source).tokens if t.kind is TokenKind.COMMENT]
        assert comments == ["# c"], source


# ── the public, platform-gated entry point on real Windows ────────────────────


@pytest.mark.platforms("windows")
def test_public_bash_fix_entry_point_applies_the_windows_post_passes() -> None:
    from tools.environments.bash_fix import fix_bash_command

    result = fix_bash_command("msiexec //a pkg.msi //qb")
    assert result.command == "msiexec /a pkg.msi /qb"
    assert result.native_flag_fixes == ("//a", "//qb")
    assert fix_bash_command("cmd /c tools/build.bat dxc").command == 'cmd /c "tools\\build.bat" dxc'
