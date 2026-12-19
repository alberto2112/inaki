"""Helpers to run the slicing engine on real SQLite files in tests."""

import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path

import sqlite_vec

from inaki.backup.slicing import cut, write_selection
from inaki.shared.backup_spec import DatabaseSpec


def make_db(path: Path, setup: Callable[[sqlite3.Connection], object]) -> Path:
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    setup(conn)
    conn.commit()
    conn.close()
    return path


def run_cut(
    tmp_path: Path,
    setup: Callable[[sqlite3.Connection], object],
    spec: DatabaseSpec,
    *,
    cutting: bool,
    agents: Iterable[str] = (),
    users: Iterable[str] = (),
    sensitive: bool = False,
) -> tuple[sqlite3.Connection, list[tuple[str, str]], Path, Path | None]:
    """Builds a db with ``setup``, cuts it; returns (conn on the output, notes, dest, sens)."""
    src = make_db(tmp_path / "src.db", setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, agents, users)
    dest = tmp_path / "out.db"
    sens = tmp_path / "sens.db" if sensitive else None
    notes = cut(src, dest, spec, sel, cutting=cutting, sensitive_dest=sens)
    conn = sqlite3.connect(dest)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    return conn, notes, dest, sens
