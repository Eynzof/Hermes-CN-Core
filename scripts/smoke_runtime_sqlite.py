"""Fail the runtime build if the bundled SQLite is unsafe or under-featured.

Core #181: the Windows runtime shipped SQLite 3.50.4, which has the WAL-reset
corruption bug, and nothing in the release noticed.  Desktop windows, the
embedded gateway and the cron ticker all open state.db concurrently, so this
is exactly the case the bug needs.  A replacement SQLite must also keep the
compile options existing databases rely on (FTS5 incl. trigram, FTS3/4,
RTREE, math functions).
"""
import sqlite3
import sys

from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable

version = sqlite3.sqlite_version
info = sqlite3.sqlite_version_info
problems = []
if is_sqlite_wal_reset_vulnerable(info):
    problems.append(
        f"SQLite {version} has the WAL-reset corruption bug "
        "(need 3.51.3+, or backports 3.50.7 / 3.44.6)"
    )

con = sqlite3.connect(":memory:")
options = {row[0] for row in con.execute("PRAGMA compile_options")}
# ENABLE_FTS3 also provides FTS4 (ENABLE_FTS4 is only an alias), so FTS4 is
# checked by creating a table below rather than by option name.
for required in ("ENABLE_FTS3", "ENABLE_FTS5", "ENABLE_RTREE", "ENABLE_MATH_FUNCTIONS"):
    if required not in options:
        problems.append(f"SQLite {version} is missing compile option {required}")

if not problems:
    con.execute("CREATE VIRTUAL TABLE t5 USING fts5(body, tokenize='trigram')")
    con.execute("INSERT INTO t5 VALUES ('会话历史搜索 session history')")
    assert con.execute("SELECT count(*) FROM t5 WHERE t5 MATCH '历史搜'").fetchone()[0] == 1
    con.execute("CREATE VIRTUAL TABLE t4 USING fts4(body)")
    con.execute("CREATE VIRTUAL TABLE r USING rtree(id, x0, x1)")
    assert con.execute("SELECT round(sqrt(16.0))").fetchone()[0] == 4.0

if problems:
    for problem in problems:
        print(f"::error::{problem}")
    sys.exit(1)
print(f"Bundled SQLite {version} OK: WAL-reset fixed, FTS3/4/5 (trigram), RTREE, math functions")
