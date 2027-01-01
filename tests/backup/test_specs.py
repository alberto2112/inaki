"""Every table and column a store's spec names exists in the module's real DDL."""

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
import sqlite_vec

from inaki.backup.slicing import write_selection
from inaki.channels.gateway.backup import GATEWAY_BACKUP_SPEC
from inaki.channels.gateway.files import _SCHEMA as GATEWAY_FILES_SCHEMA
from inaki.channels.gateway.sessions import _SCHEMA as GATEWAY_SESSIONS_SCHEMA
from inaki.channels.gateway.store import _CREATE_DEVICES, _CREATE_TOOLSETS
from inaki.channels.telegram.files.backup import TELEGRAM_FILES_BACKUP_SPEC
from inaki.channels.telegram.files.repo import _CREATE_TABLE as TELEGRAM_FILES_DDL
from inaki.identity.adapters.backup import IDENTITY_BACKUP_SPEC
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as IDENTITY_SCHEMA
from inaki.memory.adapters.backup import HISTORY_BACKUP_SPEC, MEMORIES_BACKUP_SPEC
from inaki.memory.adapters.sqlite_history_store import (
    _CREATE_IDENTITY_TABLE,
    _CREATE_INSTRUCTIONS_TABLE,
    _CREATE_STATE_TABLE,
)
from inaki.memory.adapters.sqlite_history_store import _CREATE_TABLE as HISTORY_DDL
from inaki.memory.adapters.sqlite_memory_repo import _CREATE_EMBEDDINGS, _CREATE_MEMORIES
from inaki.perception.adapters.face_metadata.sqlite_message_face_metadata_repo import (
    _CREATE_TABLE as FACE_METADATA_DDL,
)
from inaki.perception.adapters.faces.backup import FACES_BACKUP_SPEC
from inaki.scheduler.adapters.backup import SCHEDULER_BACKUP_SPEC
from inaki.scheduler.adapters.sqlite_repo import _CREATE_LOGS_TABLE, _CREATE_TASKS_TABLE
from inaki.shared.backup_spec import DatabaseSpec


def _history(conn: sqlite3.Connection) -> None:
    for ddl in (
        HISTORY_DDL,
        _CREATE_STATE_TABLE,
        _CREATE_IDENTITY_TABLE,
        _CREATE_INSTRUCTIONS_TABLE,
        FACE_METADATA_DDL,
    ):
        conn.execute(ddl)


def _memories(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_MEMORIES)
    conn.execute(_CREATE_EMBEDDINGS)


def _gateway(conn: sqlite3.Connection) -> None:
    for statement in (*GATEWAY_SESSIONS_SCHEMA, *GATEWAY_FILES_SCHEMA):
        conn.execute(statement)
    conn.execute(_CREATE_DEVICES)
    conn.execute(_CREATE_TOOLSETS)


def _scheduler(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TASKS_TABLE)
    conn.execute(_CREATE_LOGS_TABLE)


CASES: list[tuple[DatabaseSpec, Callable[[sqlite3.Connection], object]]] = [
    (HISTORY_BACKUP_SPEC, _history),
    (MEMORIES_BACKUP_SPEC, _memories),
    (GATEWAY_BACKUP_SPEC, _gateway),
    (TELEGRAM_FILES_BACKUP_SPEC, lambda c: c.execute(TELEGRAM_FILES_DDL)),
    (SCHEDULER_BACKUP_SPEC, _scheduler),
    (IDENTITY_BACKUP_SPEC, lambda c: c.executescript(IDENTITY_SCHEMA)),
    (FACES_BACKUP_SPEC, lambda c: None),
]


@pytest.mark.parametrize("spec,ddl", CASES, ids=[c[0].kind for c in CASES])
def test_spec_names_only_what_the_ddl_defines(
    spec: DatabaseSpec, ddl: Callable[[sqlite3.Connection], object], tmp_path: Path
) -> None:
    sel = tmp_path / "sel.db"
    write_selection(sel, ["a"], ["u"])
    conn = sqlite3.connect(":memory:")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    ddl(conn)
    conn.execute("ATTACH DATABASE ? AS sel", (str(sel),))
    for rule in spec.tables:
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{rule.table}")')]
        assert columns, f"{spec.kind}: table {rule.table} is not in the DDL"
        for clause in (rule.keep, rule.sensitive, rule.never):
            if clause:
                conn.execute(f'SELECT COUNT(*) FROM "{rule.table}" WHERE {clause}').fetchall()
        for statement in rule.rewrite:
            conn.execute(statement)
        if rule.id_column:
            assert rule.id_column in columns
        if rule.vec is not None:
            assert rule.vec.key_column in columns
            base = [r[1] for r in conn.execute(f'PRAGMA table_info("{rule.vec.base_table}")')]
            assert rule.vec.base_key in base
    for query in spec.closures:
        conn.execute(query.sql).fetchall()
