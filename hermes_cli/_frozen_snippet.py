"""[CN-fork] P-119: runs the file tools' own Python snippet, read from stdin, in a child of the frozen runtime.

Started as ``[sys.executable, "-m", "hermes_cli._frozen_snippet"]`` by ``ShellFileOperations._exec_python_snippet``;
a frozen runtime has no interpreter that could take the snippet as ``-c``.
"""
import sys

if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    exec(compile(sys.stdin.buffer.read().decode("utf-8"), "<snippet>", "exec"), {"__name__": "__main__"})
