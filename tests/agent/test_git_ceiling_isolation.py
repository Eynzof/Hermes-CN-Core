"""_git_root honours GIT_CEILING_DIRECTORIES and .git isolation boundaries."""

import shutil
import subprocess
from pathlib import Path

from agent import coding_context as cc


def _git_init(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([shutil.which("git") or "git", "-C", str(path), "init", "-q"], check=True)


def test_git_ceiling_stops_walk_before_ceiling_and_keeps_ceiling_self(tmp_path, monkeypatch):
    outer = tmp_path / "outer_repo"
    _git_init(outer)
    task = outer / "task_dir"
    task.mkdir()
    (task / "pyproject.toml").write_text("[project]\nname='task'\n", encoding="utf-8")
    bare_task = outer / "bare_task"
    bare_task.mkdir()
    nested = outer / "nested_repo"
    _git_init(nested)

    # Multiple entries via os.pathsep, unrelated ceiling first.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path / "unrelated") + __import__("os").pathsep + str(outer))

    assert cc._git_root(task) is None
    assert cc._git_root(bare_task) is None
    # Nested repo strictly below the ceiling is still found before ascending into the ceiling.
    nested_sub = nested / "sub"
    nested_sub.mkdir()
    assert cc._git_root(nested_sub) == nested.resolve()
    # Like git, a ceiling directory itself may be the cwd and have its own .git checked.
    assert cc._git_root(outer) == outer.resolve()

    block = cc.build_coding_workspace_block(bare_task)
    assert block == "" or "- Branch:" not in block
    full_task = cc.build_coding_workspace_block(task)
    assert f"- Root: {outer.resolve()}" not in full_task.splitlines()
    assert "- Branch:" not in full_task


def test_invalid_git_markers_stop_walk_and_block_outer_leak(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    outer = tmp_path / "outer_repo"
    _git_init(outer)
    task = outer / "task"
    task.mkdir()
    (task / "pyproject.toml").write_text("[project]\nname='t'\n", encoding="utf-8")

    # 1. Empty .git directory
    (task / ".git").mkdir()
    assert cc._git_root(task) is None
    block = cc.build_coding_workspace_block(task)
    assert f"- Root: {outer.resolve()}" not in block.splitlines() and "- Branch:" not in block

    # 2. Empty .git marker file
    (task / ".git").rmdir()
    (task / ".git").write_text("", encoding="utf-8")
    assert cc._git_root(task) is None

    # 3. Non-gitdir .git marker file
    (task / ".git").write_text("gitdir:\n", encoding="utf-8")
    assert cc._git_root(task) is None

    # 4. Valid gitfile worktree pointer
    wt = outer / "wt_task"
    wt.mkdir()
    gitfile_target = outer / ".git" / "worktrees" / "wt_task"
    (wt / ".git").write_text(f"gitdir: {gitfile_target}\n", encoding="utf-8")
    assert cc._git_root(wt) == wt.resolve()


def test_worktree_guidance_requires_ask_before_commit(monkeypatch, tmp_path):
    linked = tmp_path / "linked"
    linked.mkdir()
    monkeypatch.setattr(cc, "_workspace_roots", lambda cwd: (linked, linked))
    monkeypatch.setattr(cc, "_git", lambda cwd, *args: "C:/repo/.git/worktrees/wt" if args[-1] == "--git-dir" else "C:/repo/.git")

    def fake_probe(argv, **kw):
        return "# branch.head wt\n"

    monkeypatch.setattr(cc, "bounded_git_probe", fake_probe)
    block = cc.build_coding_workspace_block(str(linked))
    note = next(line for line in block.splitlines() if line.startswith("- Worktree: linked"))
    assert "only if asked" in note
    assert "commit and push" in note and "PR" in note


def test_git_ceilings_refusal_scope_and_invalid_entries(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    # Refusal scope raises from terminal_env: must NOT borrow process env.
    def _refuse(_name, _default=""):
        raise RuntimeError("terminal policy unavailable")

    monkeypatch.setattr("tools.terminal_scope.terminal_env", _refuse)
    assert cc._git_ceilings() == frozenset()

    # Invalid/NUL path entry is skipped without crashing while valid entry survives.
    monkeypatch.setattr("tools.terminal_scope.terminal_env", lambda _n, _d="": f"bad\x00dir{__import__('os').pathsep}{tmp_path}")
    assert cc._git_ceilings() == frozenset({tmp_path.resolve()})

    # OSError from Path.resolve is skipped without dropping valid entries.
    orig_resolve = Path.resolve
    def _flaky_resolve(self, *args, **kwargs):
        if self.name == "unresolvable":
            raise OSError("boom")
        return orig_resolve(self, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", _flaky_resolve)
    monkeypatch.setattr("tools.terminal_scope.terminal_env", lambda _n, _d="": f"{tmp_path / 'unresolvable'}{__import__('os').pathsep}{tmp_path}")
    assert cc._git_ceilings() == frozenset({orig_resolve(tmp_path)})
