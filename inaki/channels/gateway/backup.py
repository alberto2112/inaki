"""What ``gateway.db`` must shed before it travels in a backup without sensitive data.

- ``dispositivos``: the token hashes of paired phones. Sensitive, and useless without the
  TLS key the pairing pinned (which does not travel either): the phones pair again.
- ``eventos`` / ``meta`` / ``leidos``: the SSE replay buffer (short retention), its
  sequence counter and the read marks that point into it. Never travel: after a move the
  buffer is meaningless and a stale ``ultimo_seq`` would hide new messages.

Sessions, session instructions, unread marks and the file index travel.
"""

from __future__ import annotations

import sqlite3

_SENSITIVE = ("dispositivos",)
_NEVER = ("eventos", "meta", "leidos")


def _count(conn: sqlite3.Connection, table: str) -> int | None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if exists is None:
        return None
    return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def scrub_gateway_for_backup(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Empties the device and replay tables of a SNAPSHOT of ``gateway.db``."""
    notes: list[tuple[str, str]] = []
    for tables, reason in ((_SENSITIVE, "sensible"), (_NEVER, "nunca")):
        for table in tables:
            count = _count(conn, table)
            if count is None:
                continue
            conn.execute(f'DELETE FROM "{table}"')
            if count:
                notes.append((f"{count} fila(s) de {table}", reason))
    return notes
