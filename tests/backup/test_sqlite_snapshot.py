"""Snapshots are consistent with a live WAL writer and scrubbed data does not survive."""

import sqlite3
import stat
from pathlib import Path

import sqlite_vec

from inaki.backup.sqlite_snapshot import schema_of, snapshot


def test_snapshot_of_wal_database_with_open_writer_has_only_committed_rows(tmp_path: Path) -> None:
    src = tmp_path / "live.db"
    writer = sqlite3.connect(src)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (x)")
    writer.execute("INSERT INTO t VALUES (1)")
    writer.commit()
    writer.execute("INSERT INTO t VALUES (2)")  # open transaction, not committed

    dest = tmp_path / "snap.db"
    assert snapshot(src, dest) == []
    writer.rollback()
    writer.close()

    assert sqlite3.connect(dest).execute("SELECT x FROM t").fetchall() == [(1,)]
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert not (tmp_path / "snap.db-wal").exists()


def test_scrubbed_rows_do_not_survive_in_free_pages(tmp_path: Path) -> None:
    src = tmp_path / "live.db"
    conn = sqlite3.connect(src)
    conn.execute("CREATE TABLE tokens (secret TEXT)")
    conn.execute("INSERT INTO tokens VALUES (?)", ("TOKEN-" + "Z" * 2000,))
    conn.execute("CREATE TABLE keep (v TEXT)")
    conn.execute("INSERT INTO keep VALUES ('ok')")
    conn.commit()
    conn.close()

    def scrub(c: sqlite3.Connection) -> list[tuple[str, str]]:
        c.execute("DELETE FROM tokens")
        return [("1 token", "sensible")]

    dest = tmp_path / "snap.db"
    assert snapshot(src, dest, scrub) == [("1 token", "sensible")]
    assert b"TOKEN-" not in dest.read_bytes()
    assert sqlite3.connect(dest).execute("SELECT v FROM keep").fetchall() == [("ok",)]
    assert not (tmp_path / "snap.db.raw").exists()
    # The live database is untouched.
    assert sqlite3.connect(src).execute("SELECT COUNT(*) FROM tokens").fetchone() == (1,)


def test_vec0_tables_survive_a_snapshot_taken_without_the_extension(tmp_path: Path) -> None:
    src = tmp_path / "mem.db"
    conn = sqlite3.connect(src)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.execute("CREATE VIRTUAL TABLE emb USING vec0(embedding FLOAT[4])")
    conn.execute(
        "INSERT INTO emb(rowid, embedding) VALUES (1, ?)",
        (sqlite_vec.serialize_float32([1, 0, 0, 0]),),
    )
    conn.commit()
    conn.close()

    dest = tmp_path / "snap.db"
    snapshot(src, dest)

    check = sqlite3.connect(dest)
    check.enable_load_extension(True)
    sqlite_vec.load(check)
    assert check.execute("SELECT rowid FROM emb").fetchall() == [(1,)]
    assert "emb" in schema_of(dest)


def test_a_hash_or_question_mark_in_the_path_still_opens_the_right_file(tmp_path: Path) -> None:
    folder = tmp_path / "a#b?c"
    folder.mkdir()
    src = folder / "live.db"
    conn = sqlite3.connect(src)
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()
    conn.close()

    dest = tmp_path / "snap.db"
    snapshot(src, dest)

    assert sqlite3.connect(dest).execute("SELECT x FROM t").fetchall() == [(7,)]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a#b?c", "snap.db"]
    assert sorted(p.name for p in folder.iterdir()) == ["live.db"]
