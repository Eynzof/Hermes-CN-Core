"""Behaviour pins for the ``auto`` shell heuristic.

``detect_command_shell`` decides whether a terminal command line was written for
bash or for PowerShell, and the ``terminal`` tool's ``shell="auto"`` default trusts
that answer.  Two things are therefore under test here and nowhere else:

* **Precision.** :data:`UNDECIDED` lists shapes the heuristic must NOT answer: a
  confident wrong answer runs the user's command in the wrong shell, so a new rule
  that starts deciding one of those is a regression, not an improvement.
* **Evidence.** Every decided case names the rule that decided it, so a test reads
  as the rule it pins (``test_heredoc_is_bash``) rather than as an expectation
  nobody can trace back.

``VERIFIED_*`` are the commands the integration was specified against; the rest is
one test per rule tier.  Tables iterate inside each test so every case runs without
multiplying per-item conftest fixture overhead.
"""

from __future__ import annotations

import time

import pytest

from terminal_backends.shell_detect import (
    MAX_ANALYZED,
    SHELL_BASH,
    SHELL_PWSH,
    ShellGuess,
    detect_command_shell,
)

#: Commands the spec requires to be decided as bash.
VERIFIED_BASH = [
    'x=abc; echo "bash:${x:1}"',
    'for f in *.txt; do wc -l "$f"; done',
    "apt-get install -y curl 2>&1 | tee /tmp/install.log",
    "cat > /tmp/notes.md <<'EOF'\nhello\nEOF",
    "docker run --rm -v $(pwd):/app node:20 npm ci",
    "chmod +x ./scripts/build.sh && ./scripts/build.sh",
    "if [ -f package.json ]; then npm ci; fi",
    "while true; do sleep 1; done &",
]

#: Commands the spec requires to be decided as pwsh.
VERIFIED_PWSH = [
    "Write-Output ('ps:' + (2+2))",
    "Get-ChildItem -Path . -Recurse -Filter *.ps1 | Select-Object -First 5",
    "$files = Get-ChildItem *.ps1 -Recurse",
    "Get-Process | Where-Object { $_.CPU -gt 50 } | Sort-Object CPU -Descending",
    "$env:PATH -split ';' | Where-Object { Test-Path $_ }",
    "[System.IO.File]::WriteAllText('out.txt', 'hi')",
    "$cfg = @{ Name = 'x'; Port = 8080 }",
    "if (Test-Path $p) { Remove-Item $p -Force }",
    "Get-ChildItem C:\\Users -Recurse -ErrorAction SilentlyContinue",
]

#: Commands the spec requires to stay undecided (the caller's default decides).
VERIFIED_UNDECIDED = [
    "git status",
    'git commit -m "Get-ChildItem"',
    "ls",
    'echo "Get-ChildItem"',
    "echo 'x=1'",
    'python -c "print(1)"',
    "# Get-ChildItem",
    "",
    "make test",
    "npm run build",
    "docker ps -a",
    "grep Foo-Bar file.txt",
]

#: Neutral commands that work under both shells: no evidence either way.
NEUTRAL = [
    "ls",
    "cd build",
    "echo hi",
    "cat README.md",
    "pwd",
    "mkdir out",
    "python script.py",
    "curl -s https://example.com",
    "git log --oneline | head -5",
    "rsync -av src/ dst/",
    "docker compose up -d",
    "echo $HOME",
]


class TestPublicApi:
    """The shape the integration is written against."""

    def test_returns_a_shell_guess(self):
        guess = detect_command_shell("Get-ChildItem")
        assert isinstance(guess, ShellGuess)
        assert guess.shell == SHELL_PWSH
        assert guess.detected is True
        assert isinstance(guess.reasons, tuple)

    def test_non_string_input_is_undecided(self):
        for value in (None, b"x=1", 123, 4.5, [], {}, object()):
            guess = detect_command_shell(value)
            assert guess == ShellGuess(SHELL_BASH, False, (), 0, 0), value

    def test_blank_input_is_undecided(self):
        for value in ("", " ", "\n\n", "\t \t", "\r\n"):
            guess = detect_command_shell(value)
            assert guess.detected is False, value
            assert guess.shell == SHELL_BASH, value

    def test_default_is_coerced(self):
        cases = (
            ("bash", SHELL_BASH),
            ("  bash  ", SHELL_BASH),
            ("pwsh", SHELL_PWSH),
            ("powershell", SHELL_PWSH),
            ("  PWSH ", SHELL_PWSH),
            ("ps7", SHELL_PWSH),
            ("pwsh.exe", SHELL_PWSH),
            ("powershell.exe", SHELL_PWSH),
            ("PowerShell 7", SHELL_PWSH),
            ("PowerShell 5.1", SHELL_PWSH),
            ("git-bash", SHELL_BASH),
            (None, SHELL_BASH),
            ("", SHELL_BASH),
            (" ", SHELL_BASH),
            ("garbage", SHELL_BASH),
            (5, SHELL_BASH),
            (b"pwsh", SHELL_BASH),
        )
        for raw, expected in cases:
            guess = detect_command_shell("git status", default=raw)  # type: ignore[arg-type]
            assert guess.detected is False, raw
            assert guess.shell == expected, raw

    def test_undecided_echoes_the_default(self):
        for default in (SHELL_BASH, SHELL_PWSH):
            for command in VERIFIED_UNDECIDED + NEUTRAL:
                guess = detect_command_shell(command, default=default)
                assert (guess.shell, guess.detected, guess.reasons) == (default, False, ()), (command, default)

    def test_default_is_keyword_only(self):
        with pytest.raises(TypeError):
            detect_command_shell("git status", SHELL_PWSH)  # type: ignore[misc]

    def test_detection_wins_over_the_default(self):
        guess = detect_command_shell("Get-ChildItem", default=SHELL_BASH)
        assert (guess.shell, guess.detected) == (SHELL_PWSH, True)

    def test_repeated_calls_are_identical(self):
        for command in VERIFIED_BASH + VERIFIED_PWSH + VERIFIED_UNDECIDED:
            assert detect_command_shell(command) == detect_command_shell(command), command

    def test_undecided_has_no_reasons(self):
        for command in VERIFIED_UNDECIDED + NEUTRAL:
            assert detect_command_shell(command).reasons == (), command

    def test_reasons_belong_to_the_winning_side(self):
        for command in VERIFIED_BASH + VERIFIED_PWSH:
            guess = detect_command_shell(command)
            assert 1 <= len(guess.reasons) <= 5, (command, guess)
            assert all(reason.startswith(guess.shell + ":") for reason in guess.reasons), (command, guess)

    def test_scores_report_the_comparison(self):
        for command in VERIFIED_BASH + VERIFIED_PWSH:
            guess = detect_command_shell(command)
            winner, loser = (
                (guess.bash_score, guess.pwsh_score)
                if guess.shell == SHELL_BASH
                else (guess.pwsh_score, guess.bash_score)
            )
            assert winner > loser, (command, guess)


class TestRobustness:
    """A malformed command must never break a tool call."""

    def test_malformed_input_returns_a_guess(self):
        cases = (
            "'",
            '"',
            "`",
            "'''",
            'echo "unterminated',
            "echo 'unterminated",
            "echo `unterminated",
            "\x00\x00",
            "x\x00=1",
            "中文 🚀 echo hi",
            "emoji 🧪 Get-ChildItem",
            "echo \xff\xfe",
            "\\" * 64,
            "((((((((((",
        )
        for command in cases:
            guess = detect_command_shell(command)
            assert isinstance(guess, ShellGuess), command
            assert guess.shell in (SHELL_BASH, SHELL_PWSH), command

    def test_unterminated_heredoc_still_is_bash(self):
        guess = detect_command_shell("cat <<EOF\nno terminator here")
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)
        assert "bash:here-doc" in guess.reasons

    def test_one_megabyte_blob_does_not_raise(self):
        guess = detect_command_shell("echo hi; " * 120_000)
        assert isinstance(guess, ShellGuess)

    def test_prefix_cap_bounds_the_work(self):
        command = "x=1; echo hi " * 20_000
        assert len(command) > MAX_ANALYZED
        started = time.monotonic()
        guess = detect_command_shell(command)
        elapsed = time.monotonic() - started
        assert guess.shell == SHELL_BASH
        assert elapsed < 5.0

    def test_pathological_prefix_is_bounded(self):
        for filler in (" ", ";", "\n", "(", "-eq ", "$"):
            started = time.monotonic()
            detect_command_shell(filler * MAX_ANALYZED)
            assert time.monotonic() - started < 5.0, filler


class TestBashEvidence:
    """One test per bash rule tier."""

    def test_shebang_is_bash(self):
        for command, label in (
            ("#!" + "/bin/bash", "bash:shebang:bash"),
            ("#!/usr/bin/env bash", "bash:shebang:bash"),
            ("#!/bin/sh", "bash:shebang:sh"),
            ("#!/usr/bin/env zsh", "bash:shebang:zsh"),
        ):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command
            assert guess.reasons[0] == label, command

    def test_non_shell_shebang_is_not_evidence(self):
        for command in ("#!/usr/bin/env python3", "#!/usr/bin/node", "#!/bin/perl"):
            assert detect_command_shell(command).detected is False, command

    def test_heredoc_is_bash(self):
        guess = detect_command_shell("cat > notes.md <<'EOF'\nbody\nEOF")
        assert guess.shell == SHELL_BASH
        assert guess.reasons[0] == "bash:here-doc"

    def test_here_string_is_bash(self):
        guess = detect_command_shell("cat <<< 'text'")
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)

    def test_param_expansion_is_bash(self):
        guess = detect_command_shell("echo ${HOME}/lib")
        assert guess.reasons[0] == "bash:param-expansion"

    def test_arith_expansion_is_bash(self):
        guess = detect_command_shell("echo $((1 + 2))")
        assert guess.reasons[0] == "bash:arith-expansion"

    def test_compound_keyword_is_bash(self):
        for command in (
            "for f in *.txt; do echo $f; done",
            "while true; do sleep 1; done",
            "until false; do sleep 1; done",
            "if [ -f x ]; then echo y; fi",
            'case "$1" in a) echo a;; esac',
            "select x in a b; do echo $x; done",
        ):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command

    def test_test_bracket_is_bash(self):
        guess = detect_command_shell('[[ -n "$1" ]]')
        assert guess.reasons[0] == "bash:test-bracket"

    def test_env_assignment_is_bash(self):
        for command in ("FOO=bar", "x=1", "LC_ALL=C sort f", "PATH=/usr/bin:$PATH ls"):
            guess = detect_command_shell(command)
            assert guess.shell == SHELL_BASH, command
            assert "bash:env-assignment" in guess.reasons, command

    def test_declaration_is_bash(self):
        for command in ("export PATH=/usr/bin", "readonly X=1", "local y=2"):
            guess = detect_command_shell(command)
            assert "bash:declaration" in guess.reasons, command

    def test_source_is_bash(self):
        for command in ("source ~/.bashrc", ". ./activate"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command
            assert guess.reasons[0].startswith("bash:source"), command

    def test_windows_relative_path_is_not_source(self):
        guess = detect_command_shell(".\\script.ps1")
        assert guess.shell == SHELL_PWSH

    def test_set_option_is_bash(self):
        for command in ("set -euo pipefail", "set -x", "set -o pipefail"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("bash:set-option"), command

    def test_trap_exit_is_bash(self):
        guess = detect_command_shell("trap 'cleanup' EXIT")
        assert guess.reasons[0] == "bash:trap-exit:EXIT"

    def test_background_ampersand_is_bash(self):
        guess = detect_command_shell("sleep 5 &")
        assert guess.reasons[0] == "bash:background"

    def test_double_ampersand_is_not_backgrounding(self):
        guess = detect_command_shell("sleep 1 && sleep 2")
        assert guess.detected is False

    def test_posix_device_path_is_bash(self):
        for command in ("ls > /dev/null", "cat /etc/hosts", "ls /proc/1"):
            guess = detect_command_shell(command)
            assert guess.shell == SHELL_BASH, command
            assert "bash:posix-path" in guess.reasons, command

    def test_admin_tool_is_bash(self):
        for command in ("sudo systemctl restart nginx", "apt-get install -y curl", "brew install jq"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command
            assert guess.reasons[0].startswith("bash:admin-tool"), command

    def test_absolute_path_command_is_bash(self):
        for command in ("./configure", "/usr/bin/python3 -V"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("bash:absolute-path"), command

    def test_command_substitution_is_bash(self):
        guess = detect_command_shell("docker run -v $(pwd):/app img")
        assert guess.reasons[0] == "bash:command-substitution"

    def test_command_substitution_yields_to_a_cmdlet_inside_it(self):
        assert detect_command_shell("echo $(Get-Date)").shell == SHELL_PWSH

    def test_posix_utility_alone_is_undecided(self):
        for command in NEUTRAL:
            assert detect_command_shell(command).detected is False, command

    def test_quoted_text_is_not_evidence(self):
        assert detect_command_shell("ls").detected is False
        for command in ('echo "Get-ChildItem"', "grep -rn 'Write-Host' .", 'git commit -m "Get-ChildItem"'):
            assert detect_command_shell(command).shell != SHELL_PWSH, command

    def test_ansi_c_quoting_is_one_string(self):
        for command in ("echo $'Get-ChildItem'", "echo $'it\\'s ; Get-ChildItem'", 'echo $"Get-ChildItem"'):
            assert detect_command_shell(command).detected is False, command

    def test_find_predicate_is_bash(self):
        for command in ("find . -name '*.py' -mtime -7", "find . -name *.ps1", "find /var -type d"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command
            assert guess.reasons[0].startswith("bash:find-predicate"), command

    def test_ps1_glob_is_not_a_script(self):
        for command in ("find . -name *.ps1", "grep -rn --include=*.ps1 x .", "ls x*.ps1"):
            assert "pwsh:script-file" not in detect_command_shell(command).reasons, command

    def test_comment_is_not_evidence(self):
        for command in ("# Get-ChildItem", "# x=1", "ls # Get-ChildItem"):
            assert detect_command_shell(command).detected is False, command


class TestPwshEvidence:
    """One test per pwsh rule tier."""

    def test_cmdlet_is_pwsh(self):
        for command in ("Get-ChildItem", "Write-Output 1", "Remove-Item x", "Sort-Object Name"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command
            assert guess.reasons[0].startswith("pwsh:cmdlet"), command

    def test_cmdlet_in_command_position_is_pwsh(self):
        for command in (
            "Get-Process | Where-Object { $_.CPU -gt 50 }",
            "if (Test-Path $p) { Remove-Item $p -Force }",
            "ls; Get-Date",
            "& Get-Item x",
        ):
            assert detect_command_shell(command).shell == SHELL_PWSH, command

    def test_custom_verb_noun_is_pwsh(self):
        guess = detect_command_shell("Foo-Bar -Path .")
        assert (guess.shell, guess.detected) == (SHELL_PWSH, True)

    def test_custom_verb_noun_mid_argument_is_not_evidence(self):
        for command in ("grep Foo-Bar file.txt", "echo Foo-Bar", "ls Foo-Bar"):
            assert detect_command_shell(command).detected is False, command
        # `grep -e` decides bash via POSIX flags, while `Foo-Bar` contributes zero pwsh score.
        guess = detect_command_shell("grep -e Foo-Bar file.txt")
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)
        assert guess.pwsh_score == 0

    def test_lowercase_hyphenated_tool_is_not_a_cmdlet(self):
        assert detect_command_shell("apt-get install -y curl").shell == SHELL_BASH

    def test_quoted_bash_is_not_bash(self):
        guess = detect_command_shell("Write-Output 'ls -la'")
        assert (guess.shell, guess.detected) == (SHELL_PWSH, True)

    def test_drive_variable_is_pwsh(self):
        for command in ("$env:PATH", "$global:x = 1", "$using:cfg", "$script:y"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("pwsh:drive-variable"), command

    def test_variable_assignment_is_pwsh(self):
        for command in ("$x = 1", "$files = Get-ChildItem", "$obj.Prop = 2"):
            guess = detect_command_shell(command)
            assert guess.shell == SHELL_PWSH, command
            assert "pwsh:variable-assignment" in guess.reasons, command

    def test_static_member_is_pwsh(self):
        for command in ("[System.IO.File]::Exists($p)", "[regex]::Match($s, $p)", "[math]::Round(1.5)"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("pwsh:static-member"), command

    def test_cast_is_pwsh(self):
        for command in ("[int]$x", "[string[]]$a", "[pscustomobject]$o"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("pwsh:cast"), command

    def test_hashtable_is_pwsh(self):
        guess = detect_command_shell("@{ Name = 'x' }")
        assert guess.reasons[0] == "pwsh:hashtable"

    def test_array_literal_is_pwsh(self):
        assert detect_command_shell("@(1, 2, 3)").reasons[0] == "pwsh:array-literal"

    def test_splat_is_pwsh(self):
        guess = detect_command_shell("Write-Host @params")
        assert "pwsh:splat:params" in guess.reasons

    def test_scoped_package_is_not_a_splat(self):
        for command in (
            "npm install @angular/core",
            "pnpm add @types/node -D",
            "yarn add @babel/core && yarn build",
            "npx @vue/cli create app",
            "ssh user@host uptime",
        ):
            assert detect_command_shell(command).detected is False, command

    def test_try_catch_is_pwsh(self):
        for command in ("try { echo hi } catch { echo err }", "try { echo hi } finally { echo done }"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command
            assert guess.reasons[0] == "pwsh:try-catch", command

    def test_bash_try_function_is_not_evidence(self):
        for command in ("try() { echo hi; }", "function try { echo hi; }"):
            assert detect_command_shell(command).detected is False, command

    def test_param_block_is_pwsh(self):
        assert detect_command_shell("param($a, $b)").reasons[0] == "pwsh:param-block"

    def test_cmdlet_binding_is_pwsh(self):
        guess = detect_command_shell("[CmdletBinding()]\nparam()")
        assert "pwsh:cmdlet-binding" in guess.reasons

    def test_requires_directive_is_pwsh(self):
        guess = detect_command_shell("#Requires -Version 7")
        assert guess.reasons[0] == "pwsh:requires"

    def test_block_comment_is_pwsh(self):
        assert detect_command_shell("<# note #>").reasons[0] == "pwsh:block-comment"

    def test_script_block_is_pwsh(self):
        for command in ("begin { }", "process { }", "end { }"):
            assert detect_command_shell(command).reasons[0] == "pwsh:script-block", command

    def test_automatic_variable_is_pwsh(self):
        for command in ("$_.Name", "$true", "$null", "$LASTEXITCODE", "$PSVersionTable"):
            guess = detect_command_shell(command)
            assert guess.reasons[0] == "pwsh:automatic-variable", command

    def test_operator_needs_a_value_beside_it(self):
        cases = (
            ("$x -eq 1", SHELL_PWSH),
            ("$x -in $list", SHELL_PWSH),
            ('if [ "$x" -eq 1 ]', None),
            # `grep -in` and `awk -f` decide bash via POSIX flags while contributing zero pwsh score.
            ("grep -in foo bar.txt", SHELL_BASH),
            ("find . -not -name x", SHELL_BASH),
            ("awk -f prog.awk data", SHELL_BASH),
        )
        for command, expected in cases:
            guess = detect_command_shell(command)
            assert (guess.shell if guess.detected else None) == expected, command
            if expected != SHELL_PWSH:
                assert guess.pwsh_score == 0, (command, guess)

    def test_backtick_continuation_is_pwsh(self):
        guess = detect_command_shell("Write-Host `\n  hi")
        assert "pwsh:backtick-continuation" in guess.reasons

    def test_filter_block_is_pwsh(self):
        for command in ("ls | %{ $_ }", "ls | ? { $_ }"):
            assert "pwsh:filter-block" in detect_command_shell(command).reasons, command

    def test_windows_path_is_pwsh(self):
        guess = detect_command_shell("Get-Item C:\\Windows")
        assert "pwsh:windows-path" in guess.reasons

    def test_windows_path_alone_is_not_decisive(self):
        # Drive paths are WEAK hints (shared across Windows tools and normalised for Git Bash).
        assert detect_command_shell("C:\\Windows").detected is False
        assert detect_command_shell("cd C:\\Windows && x=1").shell == SHELL_BASH

    def test_ps1_reference_is_pwsh(self):
        assert "pwsh:script-file" in detect_command_shell("Get-Item build.ps1").reasons

    def test_ps1_at_command_position_is_decisive(self):
        for command in (".\\build.ps1", "./deploy.ps1"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command
            assert guess.reasons[0].startswith("pwsh:script-command"), command

    def test_ps1_as_an_argument_is_only_strong(self):
        guess = detect_command_shell("Get-Item build.ps1")
        assert "pwsh:script-file" in guess.reasons
        assert not any(reason.startswith("pwsh:script-command") for reason in guess.reasons)

    def test_dot_sourced_ps1_is_pwsh_not_bash(self):
        for command in (". .\\build.ps1", ".\\build.ps1 -Configuration Release"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command
            assert not any(reason.startswith("bash:source") for reason in guess.reasons), command

    def test_named_parameter_with_its_command_is_pwsh(self):
        for command in ("Get-Item -LiteralPath x", "Get-ChildItem -ErrorAction Stop"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command

    def test_named_parameter_alone_is_a_hint_not_evidence(self):
        for command in ("ls -Recurse", "rm -Recurse -Force C:\\foo", "echo -Recurse"):
            assert detect_command_shell(command).detected is False, command
        # `head -c` is a STRONG POSIX flag command, outranking the WEAK `-Recurse` hint.
        guess = detect_command_shell("head -c 5 -Recurse")
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)

    def test_host_flag_is_pwsh(self):
        for command in ("-NoProfile -Command x", "-ExecutionPolicy Bypass"):
            guess = detect_command_shell(command)
            assert guess.reasons[0].startswith("pwsh:host-flag"), command

    def test_alias_is_pwsh(self):
        for command in ("gci", "iex", "iwr", "foreach", "measure"):
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command
            assert guess.reasons[0].startswith("pwsh:alias"), command


class TestAmbiguityPolicy:
    """The cases where the honest answer is "no decision"."""

    def test_shell_wrapper_is_undecided(self):
        for command in (
            'powershell -NoProfile -Command "Get-ChildItem"',
            'pwsh -c "Get-ChildItem"',
            "cmd /c dir",
            'bash -lc "ls -la"',
            "powershell.exe -File build.ps1",
        ):
            guess = detect_command_shell(command)
            assert guess.detected is False, command
            assert guess.shell == SHELL_BASH, command

    def test_tie_is_undecided(self):
        guess = detect_command_shell("x=1; Get-ChildItem")
        assert guess.detected is False
        assert guess.bash_score == guess.pwsh_score

    def test_weak_tier_is_capped(self):
        many = detect_command_shell(
            "curl -s https://example.com | tee log 2>&1 && echo $HOME || git status --short"
        )
        few = detect_command_shell("curl -s https://example.com && echo $HOME")
        assert many.detected is False
        assert many.bash_score == few.bash_score == 3

    def test_one_strong_signal_beats_the_whole_weak_pile(self):
        guess = detect_command_shell(
            "curl -s https://example.com | tee log && git status --short build.ps1"
        )
        assert (guess.shell, guess.detected) == (SHELL_PWSH, True)
        assert (guess.bash_score, guess.pwsh_score) == (3, 4)

    def test_one_decisive_signal_beats_a_strong_plus_a_weak(self):
        guess = detect_command_shell("x=1; gci -Recurse")
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)
        assert (guess.bash_score, guess.pwsh_score) == (8, 5)

    def test_higher_score_wins(self):
        cases = (
            ("rm -rf /tmp && Get-ChildItem", SHELL_PWSH),
            ("for f in *.ps1; do echo $f; done", SHELL_BASH),
            ("Get-ChildItem | sort", SHELL_PWSH),
            ("chmod +x build.sh | tee log", SHELL_BASH),
        )
        for command, expected in cases:
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (expected, True), command


class TestVerifiedExamples:
    """The exact commands the integration was specified against."""

    def test_verified_bash_command(self):
        for command in VERIFIED_BASH:
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), command

    def test_verified_pwsh_command(self):
        for command in VERIFIED_PWSH:
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_PWSH, True), command

    def test_verified_undecided_command(self):
        for command in VERIFIED_UNDECIDED:
            guess = detect_command_shell(command)
            assert (guess.shell, guess.detected) == (SHELL_BASH, False), command


class TestWindowsDrivePathRouting:
    """Windows drive paths alone must not hijack POSIX or neutral commands to PowerShell."""

    def test_posix_commands_with_short_flags_and_drive_paths_decide_bash(self):
        cases = (
            r"rm -rf C:\Users\alice\AppData\Local\Temp\demo-dir",
            r"ls -la C:\Users",
            r"mkdir -p C:\a\b",
            r"cp -rf C:\a C:\b",
            r"mv -f C:\a C:\b",
            r"grep -rn foo C:\src",
            r"tar -xzf C:\a.tgz",
            r'sed -i "s/a/b/" C:\f',
            r"wc -l C:\f",
            r"cat -n C:\f",
            r"head -n 10 C:\f",
            r"tail -n 20 C:\f",
            r"diff -u C:\a C:\b",
            r"sort -u C:\f",
            r"uniq -c C:\f",
            r"cut -d, -f1 C:\f",
            r"ln -s C:\a C:\b",
            r"xargs -n 1 echo < C:\f",
        )
        for default in (SHELL_BASH, SHELL_PWSH):
            for command in cases:
                guess = detect_command_shell(command, default=default)
                assert (guess.shell, guess.detected) == (SHELL_BASH, True), (command, default, guess)
                assert any(
                    reason.startswith("bash:posix-command-flags:") for reason in guess.reasons
                ), (command, guess)

    def test_drive_paths_without_pwsh_syntax_stay_undecided(self):
        cases = (
            r"C:\Windows",
            r"git -C C:\repo status",
            r"python C:\a.py",
            r"echo hi > C:\out.txt",
            r"grep foo C:\a.txt",
            r"wc C:\a.txt",
            r"cd C:\repo\ && ls",
            r"echo C:\tmp",
        )
        for default in (SHELL_BASH, SHELL_PWSH):
            for command in cases:
                guess = detect_command_shell(command, default=default)
                assert (guess.shell, guess.detected, guess.reasons) == (default, False, ()), (
                    command,
                    default,
                    guess,
                )

    def test_pwsh_anchored_commands_with_drive_paths_still_decide_pwsh(self):
        cases = (
            r"Get-Item C:\Windows",
            r"gci C:\Windows",
            r"Remove-Item -Recurse -Force C:\foo",
            r"Copy-Item C:\a C:\b",
            r"& C:\Windows\System32\notepad.exe",
        )
        for default in (SHELL_BASH, SHELL_PWSH):
            for command in cases:
                guess = detect_command_shell(command, default=default)
                assert (guess.shell, guess.detected) == (SHELL_PWSH, True), (command, default, guess)
                assert "pwsh:windows-path" in guess.reasons, (command, guess)

    def test_pwsh_named_switches_on_shared_commands_never_trigger_posix_flags(self):
        cases = (
            "ls -Recurse",
            r"rm -Recurse -Force C:\foo",
            r"cp -Recurse -Force C:\a C:\b",
            "ls -recurse",
            r"rm -force C:\foo",
            r"cat -raw C:\foo.txt",
        )
        for default in (SHELL_BASH, SHELL_PWSH):
            for command in cases:
                guess = detect_command_shell(command, default=default)
                assert (guess.shell, guess.detected) == (default, False), (command, default, guess)

    def test_adversarial_posix_flag_inputs_stay_linear(self):
        hostile = (
            ";rm " * 50_000,
            ";rm -" + "a" * MAX_ANALYZED + "-",
            ";rm -" + ("a" * 200 + "-") * 500,
            "; " * 100_000,
            "(   " * 50_000,
        )
        for command in hostile:
            started = time.monotonic()
            guess = detect_command_shell(command)
            assert time.monotonic() - started < 5.0
            assert isinstance(guess, ShellGuess)

    def test_detected_bash_command_normalizes_drive_path_for_git_bash(self):
        from terminal_backends.bash_fix import _Scanner

        command = r"rm -rf C:\Users\alice\AppData\Local\Temp\demo-dir"
        for default in (SHELL_BASH, SHELL_PWSH):
            guess = detect_command_shell(command, default=default)
            assert (guess.shell, guess.detected) == (SHELL_BASH, True), (default, guess)
        fixed = _Scanner(command).fix()
        assert fixed.command == "rm -rf C:/Users/alice/AppData/Local/Temp/demo-dir"
        assert fixed.path_changes == (r"C:\Users\alice\AppData\Local\Temp\demo-dir",)

    @pytest.mark.platforms("windows")
    def test_detected_bash_command_rewritten_by_fix_bash_command_on_windows(self):
        from terminal_backends.bash_fix import fix_bash_command

        command = r"rm -rf C:\Users\alice\AppData\Local\Temp\demo-dir"
        guess = detect_command_shell(command, default=SHELL_PWSH)
        assert (guess.shell, guess.detected) == (SHELL_BASH, True)
        fixed = fix_bash_command(command)
        assert fixed.command == "rm -rf C:/Users/alice/AppData/Local/Temp/demo-dir"
        assert fixed.path_changes == (r"C:\Users\alice\AppData\Local\Temp\demo-dir",)

