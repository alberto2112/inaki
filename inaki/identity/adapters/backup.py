"""What ``identity.db`` must shed before it travels in a backup without sensitive data.

Registration tokens (``tokens``) are credentials: a pending one, restored elsewhere, would
still let someone link an account. Users and links are kept.
"""

from __future__ import annotations

import sqlite3


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def scrub_identity_for_backup(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Removes the registration tokens from a SNAPSHOT of ``identity.db``."""
    if not _has_table(conn, "tokens"):
        return []
    (count,) = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()
    conn.execute("DELETE FROM tokens")
    return [(f"{count} token(s) de registro", "sensible")] if count else []
