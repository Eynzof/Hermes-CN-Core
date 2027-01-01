"""Portable files survive a real full backup and import, including a live Desktop database."""
from argparse import Namespace
from contextlib import closing
from pathlib import Path
import zipfile

import pytest

from hermes_cli import backup
from hermes_cli.sqlite_safe_read import connect_tracked


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    (root / "config.yaml").write_text("model: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)
    monkeypatch.setattr("hermes_cli.gateway._is_service_running", lambda: False)
    return root


@pytest.mark.parametrize("keep_host", [False, True])
def test_media_and_citations_survive_both_profiles_but_runtime_data_stays_local(home, tmp_path, keep_host):
    archive = tmp_path / "home.zip"
    homes = (home, home / "profiles/work")
    durable = [base / "cache" / name / "nested/item" for base in homes for name in backup._KEPT_CACHE_SUBDIRS]
    durable.append(home / "skills/example/cache/private")
    local = [base / path for base in homes for path in (
        "cache/catalog.json", "cache/spill/output", "cache/stamp", "installs/python", "tools/bin")]
    for path in durable + local:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original")
    assert backup.run_backup(Namespace(output=str(archive)))
    with zipfile.ZipFile(archive, "a") as zf:
        for path in durable:
            assert zf.read(path.relative_to(home).as_posix()) == b"original"
            path.unlink()
        for path in local:
            rel = path.relative_to(home).as_posix()
            assert rel not in zf.namelist()
            zf.writestr(rel, b"foreign runtime")
    assert backup.run_import(Namespace(zipfile=str(archive), force=True, keep_host=keep_host)) is None
    assert [p for p in durable if not p.exists() or p.read_bytes() != b"original"] == []
    assert all(path.read_bytes() == b"original" for path in local)


_DATABASES = ["desktop-ui.sqlite", "profiles/work/ui.sqlite3", "data/index.bin"]


@pytest.mark.parametrize("rel", _DATABASES)
def test_wal_snapshot_is_self_contained_without_opening_the_live_database_as_bytes(home, tmp_path, rel):
    db = home / rel
    db.parent.mkdir(parents=True, exist_ok=True)
    archive = tmp_path / "wal.zip"
    with closing(connect_tracked(db)) as holder:
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute("CREATE TABLE pages (title TEXT)")
        holder.execute("INSERT INTO pages VALUES ('in wal')")
        holder.commit()
        assert Path(f"{db}-wal").stat().st_size > 0
        assert backup.run_backup(Namespace(output=str(archive)))
        with zipfile.ZipFile(archive) as zf:
            assert not any(name.startswith(f"{rel}-") for name in zf.namelist())
            snapshot = Path(zf.extract(rel, tmp_path / "copy"))
        with closing(connect_tracked(snapshot)) as restored:
            assert restored.execute("SELECT * FROM pages").fetchall() == [("in wal",)]


@pytest.mark.parametrize("rel", _DATABASES)
def test_legacy_zip_restores_pages_into_existing_connection_and_discards_sidecars(home, tmp_path, rel):
    db = home / rel
    db.parent.mkdir(parents=True, exist_ok=True)
    archive = tmp_path / "old.zip"
    with closing(connect_tracked(tmp_path / "snapshot")) as donor:
        donor.execute("CREATE TABLE pages (title TEXT)")
        donor.execute("INSERT INTO pages VALUES ('restored')")
        donor.commit()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(".hermes/config.yaml", "model: {}\n")
        for sidecar in ("-wal", "-shm", "-journal"):
            zf.writestr(f".hermes/{rel}{sidecar}", b"foreign")
        zf.write(tmp_path / "snapshot", f".hermes/{rel}")
    with closing(connect_tracked(db)) as live:
        live.execute("CREATE TABLE pages (title TEXT)")
        assert live.execute("SELECT * FROM pages").fetchall() == []
        assert backup.run_import(Namespace(zipfile=str(archive), force=True)) is None
        assert live.execute("SELECT * FROM pages").fetchall() == [("restored",)]
    assert all(not Path(f"{db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))


def test_keep_host_does_not_prune_a_missing_desktop_database(home, tmp_path):
    archive = tmp_path / "partial.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "model: {}\n")
    db = home / "desktop-ui.sqlite"
    with closing(connect_tracked(db)) as conn:
        conn.execute("CREATE TABLE pages (title TEXT)")
    assert backup.run_import(Namespace(zipfile=str(archive), force=True, keep_host=True)) is None
    assert db.is_file()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("name", ["desktop-ui.sqlite", "state.db"])
def test_sqlite_snapshot_does_not_release_an_existing_write_reservation(home, tmp_path, name):
    import subprocess
    import sys

    db = home / name
    with closing(connect_tracked(db)) as writer:
        writer.execute("CREATE TABLE ledger (id INTEGER)")
        writer.execute("BEGIN IMMEDIATE")
        assert backup._snapshot_db(db, tmp_path / "copy.db")
        # A raw open/close to inspect the journal mode releases this process's POSIX locks.
        contender = subprocess.run(
            [sys.executable, "-c", "import sqlite3, sys; sqlite3.connect(sys.argv[1], timeout=0).execute('BEGIN IMMEDIATE')", str(db)],
            capture_output=True, text=True, timeout=15, check=False)
        assert "database is locked" in contender.stderr


def test_quick_snapshot_skips_sidecars_in_recursive_directories(home):
    db = home / "kanban/boards/team/board.sqlite3"
    db.parent.mkdir(parents=True)
    with closing(connect_tracked(db)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE board (id INTEGER)")
        snapshot = backup.quick_snapshot_dir(backup.create_quick_snapshot(hermes_home=home), home)
        saved = snapshot / db.relative_to(home)
        assert not list(saved.parent.glob("board.sqlite3-*"))
        live.execute("INSERT INTO board VALUES (1)")
        live.commit()
        assert backup.restore_quick_snapshot(snapshot.name, home)
        assert live.execute("SELECT * FROM board").fetchall() == []


@pytest.mark.parametrize("filename", ["data.sqlite", "state.db"])
def test_declared_external_store_uses_same_snapshot_and_restore(home, tmp_path, install_memory_provider, filename):
    install_memory_provider(home, ".memstore")
    (home / "config.yaml").write_text("memory:\n  provider: declaring\n")
    db = tmp_path / ".memstore" / filename
    db.parent.mkdir()
    archive = tmp_path / "provider.zip"
    with closing(connect_tracked(db)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE notes (id INTEGER)")
        live.execute("INSERT INTO notes VALUES (1)")
        live.commit()
        assert backup.run_backup(Namespace(output=str(archive)))
        with zipfile.ZipFile(archive, "a") as zf:
            assert f"_external/.memstore/{filename}-wal" not in zf.namelist()
            zf.writestr(f"_external/.memstore/{filename}-journal", b"foreign")
        live.execute("DELETE FROM notes")
        live.commit()
        assert backup.run_import(Namespace(zipfile=str(archive), force=True)) is None
        assert live.execute("SELECT * FROM notes").fetchall() == [(1,)]
    assert not Path(f"{db}-journal").exists()
    assert not (db.parent / "gateway.lock").exists()


def test_new_desktop_database_is_validated_before_publication(home, tmp_path):
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "model: {}\n")
        zf.writestr("desktop-ui.sqlite", b"incomplete database")
    assert backup.run_import(Namespace(zipfile=str(archive), force=True)) == 1
    assert not (home / "desktop-ui.sqlite").exists()


@pytest.mark.parametrize("name", ["desktop-ui.sqlite", "state.db"])
def test_transient_exclusive_lock_still_uses_the_one_step_wal_copy(home, tmp_path, monkeypatch, name):
    """Release a real exclusive lock as soon as SQLite reports the first busy journal probe."""
    import sqlite3
    import threading

    source = home / name
    snapshot = tmp_path / "copy.db"
    busy, steps = [], []
    connect = sqlite3.connect
    caller = threading.get_ident()

    class RecordingSource(sqlite3.Connection):
        def execute(self, statement, *args):
            try:
                return super().execute(statement, *args)
            except sqlite3.OperationalError as exc:
                busy.append(exc.sqlite_errorcode)
                holder.close()
                raise

        def backup(self, target, **kwargs):
            steps.append((kwargs["pages"], threading.get_ident() == caller))
            return super().backup(target, **kwargs)

    def observing_connect(database, *args, **kwargs):
        if "mode=ro" in str(database):
            kwargs["factory"] = RecordingSource
        return connect(database, *args, **kwargs)

    with closing(connect_tracked(source)) as holder:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        assert holder.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        holder.execute("CREATE TABLE entries(id INTEGER)")
        holder.execute("INSERT INTO entries VALUES (1)")
        holder.commit()
        monkeypatch.setattr(sqlite3, "connect", observing_connect)
        assert backup._snapshot_db(source, snapshot)
    assert busy == [sqlite3.SQLITE_BUSY]
    assert steps == [(-1, False)]
    with closing(connect_tracked(snapshot)) as saved:
        assert saved.execute("SELECT * FROM entries").fetchall() == [(1,)]


def test_external_gateway_locks_are_never_exported_or_restored(home, tmp_path, install_memory_provider):
    install_memory_provider(home, ".memstore")
    (home / "config.yaml").write_text("memory: {provider: declaring}\n")
    directory = tmp_path / ".memstore"
    directory.mkdir()
    lock = directory / "gateway.lock"
    lock.write_text("local process")
    archive = tmp_path / "external.zip"
    assert backup.run_backup(Namespace(output=str(archive)))
    member = "_external/.memstore/gateway.lock"
    with zipfile.ZipFile(archive, "a") as zf:
        assert member not in zf.namelist()
        zf.writestr(member, b"foreign process")
    assert backup._iter_external_files(lock) == []
    assert backup._import_member_rel(member, "") == (".memstore/gateway.lock", True)
    assert backup.run_import(Namespace(zipfile=str(archive), force=True)) is None
    assert lock.read_text() == "local process"


def test_mixed_case_runtime_trees_are_excluded_at_both_profile_roots(home, tmp_path):
    local = ["Installs/python", "Cache/spill/x", "Profiles/work/cache/spill/y", "Profiles/work/TOOLS/bin",
             "Profiles/.work.BACKUP-STAGING-123/config.yaml", "PROFILES/.clone.STAGING-7/data"]
    durable = ["Cache/Images/root.jpg", "Profiles/work/CACHE/Citations/work.txt", "skills/my/Cache/spill"]
    for name in local + durable:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("local")
    archive = tmp_path / "case.zip"
    assert backup.run_backup(Namespace(output=str(archive)))
    with zipfile.ZipFile(archive, "a") as zf:
        # Case-insensitive volumes return the spelling of the first directory created.
        names = {member.casefold() for member in zf.namelist()}
        assert not {name.casefold() for name in local} & names
        assert {name.casefold() for name in durable} <= names
        for name in local:
            zf.writestr(name, "foreign")
    for name in durable:
        (home / name).unlink()
    assert backup.run_import(Namespace(zipfile=str(archive), force=True)) is None
    assert all((home / name).read_text() == "local" for name in local + durable)
