"""Consistent snapshots of live SQLite databases.

``VACUUM INTO`` reads the database inside one read transaction, so the copy is
consistent even in WAL mode and with the daemon writing at the same time — a plain file
copy can miss pages that still live in the ``-wal`` file. The snapshot is written
straight to its destination (no temp file in the SQLite temp dir, which can be a tmpfs
inside the unit's ``MemoryMax``).

When a module scrubs the snapshot, a second ``VACUUM INTO`` rewrites it so the deleted
rows do not survive in free pages.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from inaki.backup.domain import Scrubber


def _readonly_uri(path: Path) -> str:
    # ``as_uri`` percent-encodes the path: a ``#`` or ``?`` in a folder name would
    # otherwise end the path and open (or create) a different file.
    return Path(path).absolute().as_uri() + "?mode=ro"


def _vacuum_into(src: Path, dest: Path) -> None:
    # Read-only URI: the snapshot never writes to the live database (no journal, no WAL
    # checkpoint on close).
    conn = sqlite3.connect(_readonly_uri(src), uri=True)
    try:
        conn.execute("VACUUM INTO ?", (str(dest),))
    finally:
        conn.close()
    os.chmod(dest, 0o600)


def snapshot(src: Path, dest: Path, scrub: Scrubber | None = None) -> list[tuple[str, str]]:
    """Writes a consistent copy of ``src`` to ``dest`` and returns the scrubber's notes.

    ``dest`` must not exist. With ``scrub``, the copy is cleaned and vacuumed again so the
    removed data is not left behind in free pages.
    """
    if scrub is None:
        _vacuum_into(src, dest)
        return []
    raw = dest.with_name(dest.name + ".raw")
    _vacuum_into(src, raw)
    try:
        conn = sqlite3.connect(raw)
        try:
            notes = scrub(conn)
            conn.commit()
        finally:
            conn.close()
        _vacuum_into(raw, dest)
    finally:
        raw.unlink(missing_ok=True)
    return notes


def schema_of(path: Path) -> dict[str, str]:
    """``name → CREATE statement`` of every table, index and view of a database file.

    Goes into the manifest so an importer can detect schema drift (no Inaki database has
    a schema version of its own).
    """
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
        ).fetchall()
    finally:
        conn.close()
    return {name: sql for name, sql in rows}
