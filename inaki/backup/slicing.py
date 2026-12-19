"""The slicing engine: cuts a database snapshot with the ``DatabaseSpec`` its module wrote.

Two passes over a snapshot, both read from the SAME declarative spec:

1. ``closure`` (read-only): what the selected agents' rows name — identity users and
   workspace paths — so the caller can build the selection db before the cut.
2. ``cut``: applies the rules (see ``inaki.shared.backup_spec`` for their order) on a
   writable copy, then ``VACUUM INTO`` the destination so removed rows leave no trace in
   free pages.

With ``cutting=False`` (a full export) only the ``never`` and ``sensitive`` rules run: the
output is what a PR1 export always produced. Fail-closed rules (unknown tables dropped,
``sqlite_sequence`` reset, vec0 rebuilt) only apply when cutting.

The selection db (``write_selection``) holds the selected agents and users; rules reach
those names only through the attached ``sel`` schema, never by string interpolation.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
from collections.abc import Collection, Iterable
from pathlib import Path

import sqlite_vec

from inaki.backup.sqlite_snapshot import _readonly_uri
from inaki.shared.backup_spec import DatabaseSpec, TableRule

Note = tuple[str, str]

_SENSITIVE_REASON = "sensible"
_NEVER_REASON = "nunca"
_UNKNOWN_TABLE = "tabla desconocida"
_VEC_SHADOW = (
    r"^{vec}_(chunks|rowids|info|auxiliary|vector_chunks\d+|metadatachunks\d+|metadatatext\d+)$"
)


def write_selection(path: Path, agents: Iterable[str], users: Iterable[str]) -> None:
    """Creates the selection db: ``agents(id)`` and ``users(id)``, mode 0600."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY)")
        conn.executemany("INSERT OR IGNORE INTO agents VALUES (?)", [(a,) for a in agents])
        conn.executemany("INSERT OR IGNORE INTO users VALUES (?)", [(u,) for u in users])
        conn.commit()
    finally:
        conn.close()
    os.chmod(path, 0o600)


def _q(name: str) -> str:
    """Quotes an identifier that comes from a spec or from ``sqlite_master`` (never user data)."""
    return '"' + name.replace('"', '""') + '"'


def _uri(path: Path, *, readonly: bool) -> str:
    uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro" if readonly else uri


def _tables(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL"
    ).fetchall()
    return {name: sql for name, sql in rows}


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({_q(table)})")]


def closure(
    snapshot: Path,
    spec: DatabaseSpec,
    sel_db: Path,
    names: Collection[str] | None = None,
) -> dict[str, set[str]]:
    """Runs the spec's closure queries read-only on ``snapshot``.

    A query over a table the snapshot lacks yields nothing (stores create tables lazily).
    ``names`` restricts it to those closures (the paths of a history are only read when a
    workspace travels by reference). Rows are parsed one at a time, never held together.
    """
    result: dict[str, set[str]] = {}
    if not spec.closures:
        return result
    conn = sqlite3.connect(_readonly_uri(snapshot), uri=True)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute("ATTACH DATABASE ? AS sel", (_readonly_uri(sel_db),))
        for query in spec.closures:
            if names is not None and query.name not in names:
                continue
            values = result.setdefault(query.name, set())
            try:
                for (value,) in conn.execute(query.sql):
                    if value is None:
                        continue
                    if query.parse is None:
                        values.add(str(value))
                    else:
                        values.update(query.parse(str(value)))
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
    finally:
        conn.close()
    return result


def _render(label: str, n: int, ids: list[str]) -> str:
    return label.format(n=n, ids=", ".join(ids))


def _rule_notes(
    conn: sqlite3.Connection, rule: TableRule, where: str, label: str, n: int
) -> list[str]:
    ids: list[str] = []
    if rule.id_column and "{ids}" in label:
        col = _q(rule.id_column)
        ids = [
            str(r[0])
            for r in conn.execute(
                f"SELECT {col} FROM {_q(rule.table)} WHERE {where} ORDER BY {col}"
            )
        ]
    return [_render(label, n, ids)] if label else []


def _create_sensitive_tables(sensitive_dest: Path, wanted: list[tuple[str, str]]) -> list[str]:
    """Creates the empty tables a sensitive rule fills; returns the ones it created."""
    created: list[str] = []
    conn = sqlite3.connect(sensitive_dest)
    try:
        have = set(_tables(conn))
        for name, sql in wanted:
            if name not in have:
                conn.execute(sql)
                created.append(name)
        conn.commit()
    finally:
        conn.close()
    os.chmod(sensitive_dest, 0o600)
    return created


def _drop_empty_sensitive(sensitive_dest: Path, tables: list[str], *, was_new: bool) -> None:
    conn = sqlite3.connect(sensitive_dest)
    try:
        for name in tables:
            (count,) = conn.execute(f"SELECT COUNT(*) FROM {_q(name)}").fetchone()
            if count == 0:
                conn.execute(f"DROP TABLE {_q(name)}")
        conn.commit()
        remaining = _tables(conn)
    finally:
        conn.close()
    if was_new and not remaining:
        sensitive_dest.unlink(missing_ok=True)


def _rebuild_vec(conn: sqlite3.Connection, rule: TableRule, create_sql: str) -> None:
    vec = rule.vec
    assert vec is not None
    columns = _columns(conn, rule.table)
    cols = ", ".join(_q(c) for c in columns)
    base = {row[0] for row in conn.execute(f"SELECT {_q(vec.base_key)} FROM {_q(vec.base_table)}")}
    key_at = columns.index(vec.key_column)
    kept = [
        row for row in conn.execute(f"SELECT {cols} FROM {_q(rule.table)}") if row[key_at] in base
    ]
    conn.execute(f"DROP TABLE {_q(rule.table)}")
    conn.execute(create_sql)
    marks = ", ".join("?" for _ in columns)
    conn.executemany(f"INSERT INTO {_q(rule.table)} ({cols}) VALUES ({marks})", kept)


def _drop_unknown(conn: sqlite3.Connection, spec: DatabaseSpec) -> list[Note]:
    known = {rule.table for rule in spec.tables}
    tables = _tables(conn)
    vec_known = [t for t in known if "vec0" in (tables.get(t) or "").lower()]
    shadows = [re.compile(_VEC_SHADOW.format(vec=re.escape(v))) for v in vec_known]
    # Unknown vec0 tables go first: dropping one removes its shadow tables with it.
    order = sorted(tables, key=lambda t: "vec0" not in tables[t].lower())
    notes: list[Note] = []
    for name in order:
        if name in known or name.startswith("sqlite_") or any(s.match(name) for s in shadows):
            continue
        if name not in _tables(conn):
            continue
        conn.execute(f"DROP TABLE {_q(name)}")
        notes.append((f"{_UNKNOWN_TABLE}: {name}", _NEVER_REASON))
    return notes


def _reset_sequences(conn: sqlite3.Connection) -> None:
    """``sqlite_sequence`` would reveal how many rows other agents had: reset it to the
    highest kept id of each table (and forget the tables that are empty now)."""
    if "sqlite_sequence" not in _tables(conn):
        return
    for (name,) in conn.execute("SELECT name FROM sqlite_sequence").fetchall():
        if name not in _tables(conn):
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (name,))
            continue
        (top,) = conn.execute(f"SELECT MAX(rowid) FROM {_q(name)}").fetchone()
        if top is None:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (name,))
        else:
            conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (top, name))


def cut(
    snapshot: Path,
    dest: Path,
    spec: DatabaseSpec,
    sel_db: Path,
    *,
    cutting: bool,
    sensitive_dest: Path | None,
) -> list[Note]:
    """Writes the sliced copy of ``snapshot`` to ``dest`` and returns the notes.

    Notes are ``(what, reason)`` with reason ``sensible`` or ``nunca``; row counts of a
    ``keep`` are NOT notes (cutting to the selection is not an omission). ``dest`` must
    not exist. ``sensitive_dest`` (sensitive tier) receives the sensitive rows, in tables
    created from the original DDL; it is created if missing and appended to otherwise.
    """
    cutting = cutting and spec.cuttable
    work = dest.with_name(dest.name + ".work")
    shutil.copyfile(snapshot, work)
    os.chmod(work, 0o600)
    notes: list[Note] = []
    sens_created: list[str] = []
    sens_new = False
    try:
        conn = sqlite3.connect(_uri(work, readonly=False), uri=True, isolation_level=None)
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            tables = _tables(conn)
            active = [rule for rule in spec.tables if rule.table in tables]
            wanted = (
                [(r.table, tables[r.table]) for r in active if r.sensitive]
                if sensitive_dest is not None
                else []
            )
            if sensitive_dest is not None:
                if wanted:
                    sens_new = not sensitive_dest.exists()
                    sens_created = _create_sensitive_tables(sensitive_dest, wanted)
            conn.execute("ATTACH DATABASE ? AS sel", (_uri(sel_db, readonly=True),))
            if sensitive_dest is not None and wanted:
                conn.execute("ATTACH DATABASE ? AS sens", (str(sensitive_dest),))
            conn.execute("BEGIN")
            for rule in active:
                table = _q(rule.table)
                # A cut applies ``keep`` FIRST, so the counts of ``never`` and ``sensitive``
                # only see the selected agents' rows: a count over the whole file would tell
                # a partial copy how much the other agents have. A rule with no ``keep``
                # spans every agent, so a cut reports nothing for it.
                if cutting and rule.keep:
                    conn.execute(f"DELETE FROM {table} WHERE NOT COALESCE(({rule.keep}), 0)")
                quiet = cutting and not rule.keep
                if rule.never:
                    (n,) = conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {rule.never}"
                    ).fetchone()
                    if n and not quiet:
                        notes += [
                            (text, _NEVER_REASON)
                            for text in _rule_notes(conn, rule, rule.never, rule.never_label, n)
                        ]
                    conn.execute(f"DELETE FROM {table} WHERE {rule.never}")
                if rule.sensitive:
                    where = rule.sensitive
                    (n,) = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()
                    if n:
                        if sensitive_dest is not None:
                            cols = ", ".join(_q(c) for c in _columns(conn, rule.table))
                            conn.execute(
                                f"INSERT INTO sens.{table} ({cols}) "
                                f"SELECT {cols} FROM main.{table} WHERE {where}"
                            )
                        if not quiet:
                            notes += [
                                (text, _SENSITIVE_REASON)
                                for text in _rule_notes(conn, rule, where, rule.sensitive_label, n)
                            ]
                    conn.execute(f"DELETE FROM {table} WHERE {rule.sensitive}")
                if cutting:
                    for statement in rule.rewrite:
                        conn.execute(statement)
                    if rule.vec is not None and rule.vec.base_table in tables:
                        _rebuild_vec(conn, rule, tables[rule.table])
            if cutting:
                notes += _drop_unknown(conn, spec)
                _reset_sequences(conn)
            conn.execute("COMMIT")
            conn.execute("DETACH DATABASE sel")
            if sensitive_dest is not None and wanted:
                conn.execute("DETACH DATABASE sens")
            conn.execute("VACUUM main INTO ?", (str(dest),))
        finally:
            conn.close()
        os.chmod(dest, 0o600)
        if sensitive_dest is not None and sens_created:
            _drop_empty_sensitive(sensitive_dest, sens_created, was_new=sens_new)
    finally:
        work.unlink(missing_ok=True)
    return notes
