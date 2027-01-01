"""The slicing engine against real SQLite files and the real DDL of each store."""

import json
import sqlite3
import stat
from pathlib import Path

import sqlite_vec

from inaki.backup.slicing import closure, cut, write_selection
from inaki.channels.gateway.backup import GATEWAY_BACKUP_SPEC
from inaki.channels.gateway.files import _SCHEMA as GATEWAY_FILES_SCHEMA
from inaki.channels.gateway.sessions import _SCHEMA as GATEWAY_SESSIONS_SCHEMA
from inaki.channels.gateway.store import _CREATE_DEVICES
from inaki.channels.telegram.files.backup import TELEGRAM_FILES_BACKUP_SPEC
from inaki.channels.telegram.files.repo import _CREATE_TABLE as TELEGRAM_FILES_DDL
from inaki.identity.adapters.backup import IDENTITY_BACKUP_SPEC
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as IDENTITY_SCHEMA
from inaki.memory.adapters.backup import HISTORY_BACKUP_SPEC, MEMORIES_BACKUP_SPEC
from inaki.memory.adapters.sqlite_history_store import (
    _CREATE_IDENTITY_TABLE,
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

from ._cutting import make_db, run_cut

SECRET_A = "TEXTO-DE-ANA-" + "a" * 40
SECRET_B = "TEXTO-DE-BEA-" + "b" * 40


# --------------------------------------------------------------------- history


def _history_setup(conn: sqlite3.Connection) -> None:
    for ddl in (HISTORY_DDL, _CREATE_STATE_TABLE, _CREATE_IDENTITY_TABLE, FACE_METADATA_DDL):
        conn.execute(ddl)
    for agent, text in (("ana", SECRET_A), ("bea", SECRET_B)):
        for _ in range(3):
            conn.execute(
                "INSERT INTO history (agent_id, role, content, created_at) "
                "VALUES (?, 'user', ?, 't')",
                (agent, text),
            )
        conn.execute("INSERT INTO agent_state VALUES (?, 'c', '1', ?, 't')", (agent, text))
        conn.execute(
            "INSERT INTO conversation_identity VALUES (?, 'telegram', '1', 'user', ?)",
            (agent, f"user-{agent}"),
        )
    conn.execute(
        "INSERT INTO message_face_metadata VALUES (1, 'ana', '', '', ?, x'00', 't')", (SECRET_A,)
    )
    conn.execute(
        "INSERT INTO message_face_metadata VALUES (4, 'bea', '', '', ?, x'00', 't')", (SECRET_B,)
    )
    conn.execute("CREATE TABLE surprise (x TEXT)")
    conn.execute("INSERT INTO surprise VALUES (?)", (SECRET_B,))


def test_history_cut_keeps_only_the_selected_agent_and_leaves_no_bytes(tmp_path: Path) -> None:
    conn, notes, dest, _ = run_cut(
        tmp_path, _history_setup, HISTORY_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    for table in ("history", "agent_state", "conversation_identity", "message_face_metadata"):
        assert conn.execute(f"SELECT DISTINCT agent_id FROM {table}").fetchall() == [("ana",)]
    conn.close()
    data = dest.read_bytes()
    assert SECRET_B.encode() not in data
    assert SECRET_A.encode() in data
    assert [n for n in notes if n[0].startswith("tabla desconocida")] == [
        ("tabla desconocida: surprise", "nunca")
    ]


def test_history_full_export_keeps_everything_including_unknown_tables(tmp_path: Path) -> None:
    conn, notes, *_ = run_cut(
        tmp_path, _history_setup, HISTORY_BACKUP_SPEC, cutting=False, agents=["ana"]
    )
    assert conn.execute("SELECT COUNT(*) FROM history").fetchone() == (6,)
    assert conn.execute("SELECT COUNT(*) FROM surprise").fetchone() == (1,)
    assert notes == []


def test_sqlite_sequence_is_reset_to_the_max_kept_id(tmp_path: Path) -> None:
    # ana rows get ids 1-3, bea 4-6. Keeping only ana must not reveal that bea had rows.
    conn, *_ = run_cut(tmp_path, _history_setup, HISTORY_BACKUP_SPEC, cutting=True, agents=["ana"])
    assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='history'").fetchone() == (3,)


def test_sequence_of_a_table_left_empty_is_forgotten(tmp_path: Path) -> None:
    conn, *_ = run_cut(tmp_path, _history_setup, HISTORY_BACKUP_SPEC, cutting=True, agents=[])
    assert conn.execute("SELECT COUNT(*) FROM history").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM sqlite_sequence").fetchone() == (0,)


def test_history_closure_names_the_users_of_the_selected_agents(tmp_path: Path) -> None:
    src = make_db(tmp_path / "h.db", _history_setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    assert closure(src, HISTORY_BACKUP_SPEC, sel) == {"users": {"user-ana"}, "paths": set()}


def test_history_closure_reads_attachment_paths_of_the_selected_agents_only(
    tmp_path: Path,
) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        _history_setup(conn)
        rows = [
            ("ana", "mirá\n@photo at /ws/telegram/a.jpg\n@caption: hola"),
            ("ana", "@analysis (for /ws/telegram/b.jpg): una cara"),
            ("ana", "en el texto libre at /etc/passwd no cuenta"),
            ("bea", "@file x.pdf (application/pdf) at /ws/gateway/bea.pdf"),
        ]
        for agent, content in rows:
            conn.execute(
                "INSERT INTO history (agent_id, role, content, created_at) "
                "VALUES (?, 'user', ?, 't')",
                (agent, content),
            )

    src = make_db(tmp_path / "h.db", setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    assert closure(src, HISTORY_BACKUP_SPEC, sel)["paths"] == {
        "/ws/telegram/a.jpg",
        "/ws/telegram/b.jpg",
    }


# -------------------------------------------------------------------- memories


def _vector(value: float) -> bytes:
    return sqlite_vec.serialize_float32([value] * 384)


A_VEC = _vector(0.25)
B_VEC = _vector(0.123456)


def _memories_setup(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_MEMORIES)
    conn.execute(_CREATE_EMBEDDINGS)
    rows = [
        ("m-a1", SECRET_A, "ana", "user", "ana-user", 0, A_VEC),
        ("m-a2", SECRET_A, "ana", "telegram", "9", 1, A_VEC),  # soft-deleted
        ("m-b1", SECRET_B, "bea", "user", "bea-user", 0, B_VEC),
        ("m-n1", SECRET_B, None, "telegram", "9", 0, B_VEC),  # no agent
    ]
    for mid, text, agent, channel, chat, deleted, vec in rows:
        conn.execute(
            "INSERT INTO memories (id, content, relevance, tags, created_at, agent_id, "
            "channel, chat_id, deleted) VALUES (?, ?, 1, '[]', 't', ?, ?, ?, ?)",
            (mid, text, agent, channel, chat, deleted),
        )
        conn.execute("INSERT INTO memory_embeddings (id, embedding) VALUES (?, ?)", (mid, vec))


def test_memories_cut_rebuilds_the_vec_index_with_only_the_kept_ids(tmp_path: Path) -> None:
    conn, notes, dest, _ = run_cut(
        tmp_path, _memories_setup, MEMORIES_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    # vec0 shadow tables are handled with their parent: none is reported as unknown.
    assert notes == []
    assert conn.execute("SELECT id FROM memories").fetchall() == [("m-a1",)]
    assert conn.execute("SELECT id FROM memory_embeddings").fetchall() == [("m-a1",)]
    nearest = conn.execute(
        "SELECT id FROM memory_embeddings WHERE embedding MATCH ? AND k = 10", (B_VEC,)
    ).fetchall()
    assert nearest == [("m-a1",)]
    conn.close()
    data = dest.read_bytes()
    assert B_VEC[:64] not in data
    assert SECRET_B.encode() not in data
    assert A_VEC[:64] in data


def test_memories_full_export_keeps_orphans_and_tombstones_and_the_vec_index(
    tmp_path: Path,
) -> None:
    conn, notes, *_ = run_cut(
        tmp_path, _memories_setup, MEMORIES_BACKUP_SPEC, cutting=False, agents=["ana"]
    )
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone() == (4,)
    assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone() == (4,)
    assert notes == []


def test_memories_closure_names_the_users_of_kept_memories(tmp_path: Path) -> None:
    src = make_db(tmp_path / "m.db", _memories_setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    assert closure(src, MEMORIES_BACKUP_SPEC, sel) == {"users": {"ana-user"}}


# --------------------------------------------------------------------- gateway


def _gateway_setup(conn: sqlite3.Connection) -> None:
    for statement in (*GATEWAY_SESSIONS_SCHEMA, *GATEWAY_FILES_SCHEMA):
        conn.execute(statement)
    conn.execute(_CREATE_DEVICES)
    conn.execute("INSERT INTO dispositivos VALUES ('d1', 'phone', 'sha1', 't', NULL)")
    for sid, user, agent in (("s-a", "ana-user", "ana"), ("s-b", "bea-user", "bea")):
        conn.execute(
            "INSERT INTO sesiones VALUES (?, ?, ?, 'persistente', ?, 't', 't')",
            (sid, user, agent, SECRET_A if agent == "ana" else SECRET_B),
        )
        conn.execute("INSERT INTO marcas_no_leido VALUES (?, ?)", (user, sid))
        conn.execute(
            "INSERT INTO instrucciones_sesion VALUES (?, ?, ?)",
            (sid, user, SECRET_A if agent == "ana" else SECRET_B),
        )
        conn.execute(
            "INSERT INTO ficheros (file_id, usuario_id, session_id, agent_id, ruta, nombre, "
            "mime, sha256, tamano, creado) VALUES (?, ?, ?, ?, ?, 'n', 'm', 's', 1, 't')",
            (f"f-{agent}", user, sid, agent, f"/ws/{agent}/file.png"),
        )
        conn.execute(
            "INSERT INTO carpetas VALUES (?, ?, ?, 0)",
            (user, f"c-{agent}", SECRET_A if agent == "ana" else SECRET_B),
        )
        conn.execute("INSERT INTO carpeta_sesiones VALUES (?, ?, ?)", (user, sid, f"c-{agent}"))
    # Another folder of the same user that holds nothing of the selected agent.
    conn.execute("INSERT INTO carpetas VALUES ('ana-user', 'c-empty', ?, 1)", (SECRET_B,))
    conn.execute(
        "INSERT INTO eventos (usuario_id, tipo, payload, creado) VALUES ('ana-user','x','{}','t')"
    )


def test_gateway_cut_keeps_the_selected_agents_sessions_and_their_children(
    tmp_path: Path,
) -> None:
    conn, notes, dest, _ = run_cut(
        tmp_path, _gateway_setup, GATEWAY_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    assert conn.execute("SELECT session_id FROM sesiones").fetchall() == [("s-a",)]
    assert conn.execute("SELECT session_id FROM instrucciones_sesion").fetchall() == [("s-a",)]
    assert conn.execute("SELECT session_id FROM marcas_no_leido").fetchall() == [("s-a",)]
    assert conn.execute("SELECT file_id FROM ficheros").fetchall() == [("f-ana",)]
    assert conn.execute("SELECT session_id FROM carpeta_sesiones").fetchall() == [("s-a",)]
    assert conn.execute("SELECT carpeta_id FROM carpetas").fetchall() == [("c-ana",)]
    assert conn.execute("SELECT COUNT(*) FROM dispositivos").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM eventos").fetchone() == (0,)
    conn.close()
    assert SECRET_B.encode() not in dest.read_bytes()
    # Devices and events span every agent: a cut drops them but reports no count, or the
    # copy would tell how much the other agents have.
    assert not any("dispositivos" in what or "eventos" in what for what, _ in notes)


def test_gateway_closure_returns_users_and_file_paths_of_the_selected_agents(
    tmp_path: Path,
) -> None:
    src = make_db(tmp_path / "g.db", _gateway_setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    assert closure(src, GATEWAY_BACKUP_SPEC, sel) == {
        "users": {"ana-user"},
        "paths": {"/ws/ana/file.png"},
    }


def test_closure_over_a_missing_table_is_empty(tmp_path: Path) -> None:
    src = make_db(tmp_path / "g.db", lambda c: c.execute("CREATE TABLE x (y)"))
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    assert closure(src, GATEWAY_BACKUP_SPEC, sel) == {"users": set(), "paths": set()}


def test_sensitive_dest_receives_the_devices_and_the_plain_copy_does_not(tmp_path: Path) -> None:
    conn, notes, dest, sens = run_cut(
        tmp_path, _gateway_setup, GATEWAY_BACKUP_SPEC, cutting=False, sensitive=True
    )
    assert sens is not None
    assert conn.execute("SELECT COUNT(*) FROM dispositivos").fetchone() == (0,)
    copy = sqlite3.connect(sens)
    assert copy.execute("SELECT device_id, token_sha256 FROM dispositivos").fetchall() == [
        ("d1", "sha1")
    ]
    assert [r[0] for r in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")] == [
        "dispositivos"
    ]
    assert ("1 fila(s) de dispositivos", "sensible") in notes
    assert b"sha1" not in dest.read_bytes()


def test_no_sensitive_rows_leaves_no_sensitive_file(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        for statement in GATEWAY_SESSIONS_SCHEMA:
            conn.execute(statement)
        conn.execute(_CREATE_DEVICES)

    _, _, _, sens = run_cut(tmp_path, setup, GATEWAY_BACKUP_SPEC, cutting=False, sensitive=True)
    assert sens is not None and not sens.exists()


# ------------------------------------------------------------------- telegram


def test_telegram_files_cut_by_agent(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        conn.execute(TELEGRAM_FILES_DDL)
        for agent, text in (("ana", SECRET_A), ("bea", SECRET_B)):
            conn.execute(
                "INSERT INTO telegram_files (agent_id, channel, chat_id, content_type, file_id, "
                "file_unique_id, caption, received_at) VALUES (?, 'telegram', '1', 'photo', "
                "'f', 'u', ?, 't')",
                (agent, text),
            )

    conn, _, dest, _ = run_cut(
        tmp_path, setup, TELEGRAM_FILES_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    assert conn.execute("SELECT agent_id FROM telegram_files").fetchall() == [("ana",)]
    conn.close()
    assert SECRET_B.encode() not in dest.read_bytes()


# ------------------------------------------------------------------- scheduler


def _scheduler_setup(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TASKS_TABLE)
    conn.execute(_CREATE_LOGS_TABLE)
    tasks = [
        (1, "consolidate_memory", {}, ""),
        (100, "agent_send", {"agent_id": "ana", "task": SECRET_A}, "ana"),
        (101, "agent_send", {"agent_id": "bea", "task": SECRET_B}, "bea"),
        # Created by ana on behalf of bea: it belongs to bea.
        (102, "agent_send", {"agent_id": "bea", "task": SECRET_B}, "ana"),
        # Created by bea on behalf of ana: it belongs to ana.
        (103, "agent_send", {"agent_id": "ana", "task": SECRET_A}, "bea"),
        # No payload agent: the creator owns it.
        (104, "channel_send", {"task": SECRET_A}, "ana"),
        (105, "shell_exec", {"command": "echo " + SECRET_A}, "ana"),
        (106, "webhook", {"url": "https://x/" + SECRET_B}, "bea"),
        (107, "channel_send", {"task": SECRET_B}, None),
    ]
    for task_id, trigger, payload, creator in tasks:
        conn.execute(
            "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, trigger_payload, "
            "schedule, created_at, created_by) VALUES (?, ?, 'recurrent', ?, ?, '* * * * *', "
            "'t', ?)",
            (task_id, f"t{task_id}", trigger, json.dumps(payload), creator),
        )
        conn.execute(
            "INSERT INTO task_logs (task_id, started_at, status) VALUES (?, 't', 'ok')",
            (task_id,),
        )


def test_scheduler_cut_follows_the_acting_agent(tmp_path: Path) -> None:
    conn, _, dest, _ = run_cut(
        tmp_path, _scheduler_setup, SCHEDULER_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    assert conn.execute("SELECT id FROM scheduled_tasks ORDER BY id").fetchall() == [
        (100,),
        (103,),
        (104,),
    ]
    assert conn.execute("SELECT DISTINCT task_id FROM task_logs ORDER BY 1").fetchall() == [
        (100,),
        (103,),
        (104,),
    ]
    conn.close()
    assert SECRET_B.encode() not in dest.read_bytes()


def test_scheduler_closure_reports_tasks_a_selected_agent_created_for_another(
    tmp_path: Path,
) -> None:
    src = make_db(tmp_path / "s.db", _scheduler_setup)
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    # 102: ana made it for bea. 107: made from the CLI (no creator), runs as nobody.
    assert closure(src, SCHEDULER_BACKUP_SPEC, sel) == {"foreign_tasks": {"102", "107"}}


def test_scheduler_sensitive_dest_holds_exactly_the_shell_and_webhook_tasks(
    tmp_path: Path,
) -> None:
    conn, notes, dest, sens = run_cut(
        tmp_path, _scheduler_setup, SCHEDULER_BACKUP_SPEC, cutting=False, sensitive=True
    )
    assert sens is not None
    copy = sqlite3.connect(sens)
    assert copy.execute("SELECT id FROM scheduled_tasks ORDER BY id").fetchall() == [
        (105,),
        (106,),
    ]
    assert conn.execute("SELECT COUNT(*) FROM scheduled_tasks").fetchone() == (6,)
    assert ("tarea(s) 105, 106: comando o webhook con posibles credenciales", "sensible") in notes


def test_scheduler_sensitive_tasks_of_unselected_agents_never_reach_the_vault(
    tmp_path: Path,
) -> None:
    _, notes, _, sens = run_cut(
        tmp_path,
        _scheduler_setup,
        SCHEDULER_BACKUP_SPEC,
        cutting=True,
        agents=["ana"],
        sensitive=True,
    )
    assert sens is not None
    copy = sqlite3.connect(sens)
    assert copy.execute("SELECT id FROM scheduled_tasks").fetchall() == [(105,)]
    assert ("tarea(s) 105: comando o webhook con posibles credenciales", "sensible") in notes


# -------------------------------------------------------------------- identity


def _identity_setup(conn: sqlite3.Connection) -> None:
    conn.executescript(IDENTITY_SCHEMA)
    users = [
        ("ana-user", None),
        ("both", json.dumps(["bea", "ana", "carl"])),
        ("only-bea", json.dumps(["bea"])),
        ("stranger", None),
    ]
    for uid, agents in users:
        conn.execute(
            "INSERT INTO usuarios VALUES (?, ?, 'guest', ?, 't', NULL)",
            (uid, SECRET_B if uid == "stranger" else uid, agents),
        )
        conn.execute("INSERT INTO vinculos VALUES ('telegram', ?, ?, '', 't', NULL)", (uid, uid))
        conn.execute("INSERT INTO vinculos VALUES ('gateway', ?, ?, '', 't', NULL)", (uid, uid))
    conn.execute("INSERT INTO tokens VALUES ('h', 'ana-user', 'invitacion', 't', 't', NULL, NULL)")


def test_identity_cut_keeps_selected_users_and_narrows_their_agents(tmp_path: Path) -> None:
    conn, notes, dest, _ = run_cut(
        tmp_path,
        _identity_setup,
        IDENTITY_BACKUP_SPEC,
        cutting=True,
        agents=["ana", "dev"],
        users=["ana-user", "both", "only-bea"],
    )
    rows = dict(conn.execute("SELECT id, agentes FROM usuarios").fetchall())
    assert set(rows) == {"ana-user", "both", "only-bea"}
    assert sorted(json.loads(rows["ana-user"])) == ["ana", "dev"]
    assert json.loads(rows["both"]) == ["ana"]
    assert json.loads(rows["only-bea"]) == []
    assert conn.execute("SELECT canal FROM vinculos").fetchall() == [("telegram",)] * 3
    assert conn.execute("SELECT COUNT(*) FROM tokens").fetchone() == (0,)
    assert ("1 token(s) de registro", "sensible") in notes
    conn.close()
    assert SECRET_B.encode() not in dest.read_bytes()


def test_identity_full_export_keeps_every_user_untouched(tmp_path: Path) -> None:
    conn, *_ = run_cut(tmp_path, _identity_setup, IDENTITY_BACKUP_SPEC, cutting=False)
    assert conn.execute("SELECT COUNT(*) FROM usuarios").fetchone() == (4,)
    assert conn.execute("SELECT agentes FROM usuarios WHERE id='ana-user'").fetchone() == (None,)
    assert conn.execute("SELECT COUNT(*) FROM vinculos").fetchone() == (8,)


def test_identity_tokens_go_to_the_sensitive_db(tmp_path: Path) -> None:
    _, _, _, sens = run_cut(
        tmp_path, _identity_setup, IDENTITY_BACKUP_SPEC, cutting=False, sensitive=True
    )
    assert sens is not None
    assert sqlite3.connect(sens).execute("SELECT sha256 FROM tokens").fetchall() == [("h",)]


# ----------------------------------------------------------------------- faces


def test_faces_are_whole_even_when_cutting(tmp_path: Path) -> None:
    def setup(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE persons (name TEXT)")
        conn.execute("INSERT INTO persons VALUES ('x')")

    conn, notes, *_ = run_cut(tmp_path, setup, FACES_BACKUP_SPEC, cutting=True, agents=[])
    assert conn.execute("SELECT name FROM persons").fetchall() == [("x",)]
    assert notes == []


def test_unknown_table_is_kept_when_the_spec_is_not_cuttable(tmp_path: Path) -> None:
    spec = DatabaseSpec(kind="k", tables=(), cuttable=False)
    conn, *_ = run_cut(
        tmp_path, lambda c: c.execute("CREATE TABLE t (x)"), spec, cutting=True, agents=[]
    )
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='t'").fetchone() == (1,)


def test_cut_writes_the_destination_with_mode_0600(tmp_path: Path) -> None:
    _, _, dest, _ = run_cut(
        tmp_path, _history_setup, HISTORY_BACKUP_SPEC, cutting=True, agents=["ana"]
    )
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert not dest.with_name(dest.name + ".work").exists()


def test_cut_does_not_touch_the_snapshot(tmp_path: Path) -> None:
    src = make_db(tmp_path / "src.db", _history_setup)
    before = src.read_bytes()
    sel = tmp_path / "sel.db"
    write_selection(sel, ["ana"], [])
    cut(src, tmp_path / "o.db", HISTORY_BACKUP_SPEC, sel, cutting=True, sensitive_dest=None)
    assert src.read_bytes() == before
