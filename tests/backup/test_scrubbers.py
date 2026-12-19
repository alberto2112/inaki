"""Each owning module decides what its database sheds before travelling (sensitive tier off).

Run through the slicing engine with ``cutting=False``: a full export keeps PR1 fidelity.
"""

import json
import sqlite3
from pathlib import Path

from inaki.channels.gateway.backup import GATEWAY_BACKUP_SPEC
from inaki.channels.gateway.sessions import _SCHEMA as GATEWAY_SESSIONS_SCHEMA
from inaki.channels.gateway.store import _CREATE_DEVICES
from inaki.identity.adapters.backup import IDENTITY_BACKUP_SPEC
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as IDENTITY_SCHEMA
from inaki.scheduler.adapters.backup import SCHEDULER_BACKUP_SPEC
from inaki.scheduler.adapters.sqlite_repo import _CREATE_LOGS_TABLE, _CREATE_TASKS_TABLE

from ._cutting import run_cut


def test_identity_drops_tokens_and_keeps_users_and_links(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        conn.executescript(IDENTITY_SCHEMA)
        conn.execute("INSERT INTO usuarios VALUES ('ana', 'Ana', 'operator', NULL, 't', NULL)")
        conn.execute("INSERT INTO tokens VALUES ('h', 'ana', 'invitacion', 't', 't', NULL, NULL)")
        conn.execute("INSERT INTO vinculos VALUES ('telegram', '42', 'ana', '', 't', NULL)")

    conn, notes, *_ = run_cut(tmp_path, setup, IDENTITY_BACKUP_SPEC, cutting=False)

    assert notes == [("1 token(s) de registro", "sensible")]
    assert conn.execute("SELECT COUNT(*) FROM tokens").fetchone() == (0,)
    assert conn.execute("SELECT id FROM usuarios").fetchall() == [("ana",)]
    assert conn.execute("SELECT COUNT(*) FROM vinculos").fetchone() == (1,)


def test_identity_without_tokens_reports_nothing(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        conn.executescript(IDENTITY_SCHEMA)

    _, notes, *_ = run_cut(tmp_path, setup, IDENTITY_BACKUP_SPEC, cutting=False)
    assert notes == []


def _gateway_sessions(conn: sqlite3.Connection) -> None:
    for statement in GATEWAY_SESSIONS_SCHEMA:
        conn.execute(statement)


def test_gateway_drops_devices_and_replay_buffer_and_keeps_sessions(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        _gateway_sessions(conn)
        conn.execute(_CREATE_DEVICES)
        conn.execute("INSERT INTO dispositivos VALUES ('d', 'phone', 'sha', 't', NULL)")
        conn.execute(
            "INSERT INTO sesiones VALUES ('s1', 'ana', 'bot', 'persistente', NULL, 't', 't')"
        )
        conn.execute(
            "INSERT INTO eventos (usuario_id, tipo, payload, creado) VALUES ('ana', 'x', '{}', 't')"
        )
        conn.execute("INSERT INTO leidos VALUES ('ana', 's1', 1)")
        conn.execute("INSERT INTO meta VALUES ('seq', 1)")

    conn, notes, *_ = run_cut(tmp_path, setup, GATEWAY_BACKUP_SPEC, cutting=False)

    assert ("1 fila(s) de dispositivos", "sensible") in notes
    assert {reason for _, reason in notes} == {"sensible", "nunca"}
    for table in ("dispositivos", "eventos", "leidos", "meta"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    assert conn.execute("SELECT session_id FROM sesiones").fetchall() == [("s1",)]


def test_gateway_snapshot_without_device_table_is_fine(tmp_path: Path) -> None:
    _, notes, *_ = run_cut(tmp_path, _gateway_sessions, GATEWAY_BACKUP_SPEC, cutting=False)
    assert notes == []


def _task(conn: sqlite3.Connection, task_id: int, trigger: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, trigger_payload, "
        "schedule, created_at) VALUES (?, ?, 'recurrent', ?, ?, '* * * * *', 't')",
        (task_id, f"t{task_id}", trigger, json.dumps(payload)),
    )
    conn.execute(
        "INSERT INTO task_logs (task_id, started_at, status) VALUES (?, 't', 'ok')", (task_id,)
    )


def test_scheduler_drops_builtins_and_credential_carrying_tasks_with_their_logs(
    tmp_path: Path,
) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        conn.execute(_CREATE_TASKS_TABLE)
        conn.execute(_CREATE_LOGS_TABLE)
        _task(conn, 1, "consolidate_memory", {})
        _task(conn, 100, "agent_send", {"agent_id": "bot", "task": "hola"})
        _task(conn, 101, "shell_exec", {"command": "curl -H 'Authorization: x'"})
        _task(conn, 102, "webhook", {"url": "https://x", "headers": {"Authorization": "Bearer y"}})
        # No headers: the credential lives in the URL itself.
        _task(conn, 103, "webhook", {"url": "https://api.telegram.org/botSECRET/sendMessage"})
        conn.execute(
            "INSERT INTO task_logs (task_id, started_at, status, output) "
            "VALUES (999, 't', 'ok', 'output of a deleted shell task')"
        )

    conn, notes, *_ = run_cut(tmp_path, setup, SCHEDULER_BACKUP_SPEC, cutting=False)

    assert conn.execute("SELECT id FROM scheduled_tasks ORDER BY id").fetchall() == [(100,)]
    assert conn.execute("SELECT task_id FROM task_logs").fetchall() == [(100,)]
    # The orphan rule runs before the task rules so it counts only logs that were already
    # orphans: the note order differs from PR1, the three notes do not.
    assert sorted(notes) == sorted(
        [
            ("1 tarea(s) builtin (el destino crea las suyas)", "nunca"),
            ("tarea(s) 101, 102, 103: comando o webhook con posibles credenciales", "sensible"),
            ("1 registro(s) de tareas que ya no existen", "nunca"),
        ]
    )
