"""Migración de los datos guardados del canal ``android`` al nombre ``gateway``.

El canal se guardaba como ``android`` en las bases y en rutas de disco. La migración
corre al arrancar el daemon, antes de abrir ningún store, y es idempotente. Lo crítico:
un dispositivo emparejado antes sigue autenticando (vínculo de identidad) y el
certificado TLS no cambia (el pin de la app).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from inaki.agents.delegation.sqlite_task_store import _SCHEMA_TASKS
from inaki.app.gateway_channel_migration import migrate_android_channel_to_gateway
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.files import _SCHEMA as _FILES_SCHEMA
from inaki.config import ChatHistoryConfig, MemoriesConfig
from inaki.config.home import set_inaki_home
from inaki.config.schema.identity import IdentityConfig
from inaki.config.schema.scheduler import SchedulerConfig
from inaki.config.schema.workspace import WorkspaceConfig
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as _IDENTITY_SCHEMA
from inaki.memory.adapters.sqlite_history_store import (
    _CREATE_IDENTITY_TABLE,
    _CREATE_STATE_TABLE,
)
from inaki.memory.adapters.sqlite_history_store import _CREATE_TABLE as _CREATE_HISTORY
from inaki.memory.adapters.sqlite_memory_repo import _CREATE_MEMORIES
from inaki.perception.adapters.face_metadata.sqlite_message_face_metadata_repo import (
    _CREATE_TABLE as _CREATE_FACES,
)
from inaki.scheduler.adapters.sqlite_repo import _CREATE_TASKS_TABLE
from tests.app.conftest import agent_cfg, global_cfg

_LOGGER = "inaki.app.migracion_canal_gateway"


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    set_inaki_home(tmp_path)
    yield tmp_path
    set_inaki_home(None)


def _db(path: Path, *ddl: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    with_ = sqlite3.connect(path)
    for statement in ddl:
        with_.executescript(statement)
    return with_


def _values(path: Path, sql: str) -> list[tuple]:
    with_ = sqlite3.connect(path)
    try:
        return with_.execute(sql).fetchall()
    finally:
        with_.close()


class _Instance:
    """Una instancia con datos del canal viejo en todos los almacenes."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.data = home / "data"
        self.ws = home / "ws"
        self.identity = self.data / "identity.db"
        self.scheduler = self.data / "scheduler.db"
        self.history = self.data / "history.db"
        self.memory = self.data / "inaki.db"
        self.bg = self.data / "background_tasks.db"
        self.gateway_db = self.data / "gateway.db"
        self.tls = self.data / "gateway_tls"
        self.old_ws = self.ws / "android"
        self.old_path = str(self.old_ws / "abc.png")
        self.new_path = str(self.ws / "gateway" / "abc.png")

    def populate(self) -> None:
        with_ = _db(self.identity, _IDENTITY_SCHEMA)
        with_.execute(
            "INSERT INTO usuarios VALUES ('u1', 'Ana', 'operator', NULL, '2026-01-01', NULL)"
        )
        with_.execute("INSERT INTO vinculos VALUES ('android', 'dev-1', 'u1', '', '2026', NULL)")
        with_.execute("INSERT INTO vinculos VALUES ('telegram', '42', 'u1', '', '2026', NULL)")
        with_.commit()
        with_.close()

        with_ = _db(
            self.history,
            _CREATE_HISTORY,
            _CREATE_STATE_TABLE,
            _CREATE_IDENTITY_TABLE,
            _CREATE_FACES,
        )
        with_.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
            "VALUES ('dev', 'user', ?, '2026', 'android', 's1')",
            (f"@image abc.png at {self.old_path}",),
        )
        with_.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
            "VALUES ('dev', 'user', 'hola', '2026', 'telegram', '42')"
        )
        with_.execute("INSERT INTO agent_state VALUES ('dev', 'android', 's1', '{}', '2026')")
        with_.execute(
            "INSERT INTO conversation_identity VALUES ('dev', 'android', 's1', 'user', 'u1')"
        )
        with_.execute(
            "INSERT INTO conversation_identity VALUES ('dev', 'android', 's2', 'android', 's2')"
        )
        with_.execute(
            "INSERT INTO message_face_metadata VALUES (1, 'dev', 'android', 's1', '[]', x'00', '2026')"
        )
        with_.commit()
        with_.close()

        with_ = _db(self.memory, _CREATE_MEMORIES)
        with_.execute(
            "INSERT INTO memories (id, content, relevance, tags, created_at, agent_id, channel, "
            "chat_id) VALUES ('m1', ?, 1.0, '[]', '2026', 'dev', 'android', 's1')",
            (f"La foto está en {self.old_path}",),
        )
        with_.commit()
        with_.close()

        with_ = _db(self.bg, _SCHEMA_TASKS)
        with_.execute(
            "INSERT INTO bg_tasks (caller_agent_id, target_agent_id, prompt, channel, chat_id, "
            "max_iterations, timeout_seconds, status, created_at) "
            "VALUES ('dev', 'sub', 'p', 'android', 's1', 5, 60, 'done', '2026')"
        )
        with_.commit()
        with_.close()

        with_ = _db(self.scheduler, _CREATE_TASKS_TABLE)
        for i, payload in enumerate(
            (
                {"target": "android:u1/s1", "text": "hola"},
                {"agent_id": "dev", "prompt": "p", "output_channel": "android:u1"},
                {"target": "telegram:42", "text": "x"},
                "no es json",
            )
        ):
            with_.execute(
                "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, "
                "trigger_payload, schedule, created_at) VALUES (?, 't', 'oneshot', 'x', ?, "
                "'s', '2026')",
                (i + 1, payload if isinstance(payload, str) else json.dumps(payload)),
            )
        with_.commit()
        with_.close()

        old_db = self.data / "android.db"
        with_ = _db(old_db, *_FILES_SCHEMA)
        with_.execute(
            "INSERT INTO ficheros (file_id, usuario_id, session_id, agent_id, ruta, nombre, mime, "
            "sha256, tamano, creado) VALUES ('f1', 'u1', 's1', 'dev', ?, 'abc.png', 'image/png', "
            "'h', 3, '2026')",
            (self.old_path,),
        )
        with_.commit()
        with_.close()
        (self.data / "android.db-wal").write_bytes(b"")

        (self.data / "android_tls").mkdir()
        (self.data / "android_tls" / "cert.pem").write_text("CERT")
        (self.data / "android_tls" / "key.pem").write_text("KEY")

        self.old_ws.mkdir(parents=True)
        (self.old_ws / "abc.png").write_bytes(b"png")
        (self.home / "users" / "android").mkdir(parents=True)
        (self.home / "users" / "android" / "u1.md").write_text("contexto")
        (self.home / "mem").mkdir()
        (self.home / "mem" / "digest_dev_android_s1.md").write_text("digest")
        (self.home / "mem" / "digest_dev_telegram_42.md").write_text("otro")

    def configs(self, **listener: Any):
        gc = global_cfg().model_copy(
            update={
                "identity": IdentityConfig(db_filename=str(self.identity)),
                "scheduler": SchedulerConfig(db_filename=str(self.scheduler)),
                "listeners": {"gateway": GatewayListenerConfig(**listener)},
            }
        )
        agent = agent_cfg("dev", channels={"gateway": {}}).model_copy(
            update={
                "memories": MemoriesConfig(db_filename=str(self.memory)),
                "chat_history": ChatHistoryConfig(db_filename=str(self.history)),
                "workspace": WorkspaceConfig(path=str(self.ws)),
            }
        )
        return gc, [agent]


@pytest.fixture
def inst(home: Path) -> _Instance:
    instance = _Instance(home)
    instance.populate()
    return instance


def _migrate(inst: _Instance, **listener: Any) -> None:
    gc, agents = inst.configs(**listener)
    migrate_android_channel_to_gateway(gc, agents, inst.home)


def test_link_device_passes_to_gateway(inst: _Instance) -> None:
    _migrate(inst)

    assert sorted(_values(inst.identity, "SELECT canal, id_externo FROM vinculos")) == [
        ("gateway", "dev-1"),
        ("telegram", "42"),
    ]


def test_history_state_and_identity_conversation(inst: _Instance) -> None:
    _migrate(inst)

    assert sorted(_values(inst.history, "SELECT channel, content FROM history")) == [
        ("gateway", f"@image abc.png at {inst.new_path}"),
        ("telegram", "hola"),
    ]
    assert _values(inst.history, "SELECT channel FROM agent_state") == [("gateway",)]
    assert sorted(
        _values(
            inst.history, "SELECT channel, chat_id, identity_channel FROM conversation_identity"
        )
    ) == [("gateway", "s1", "user"), ("gateway", "s2", "gateway")]
    assert _values(inst.history, "SELECT channel FROM message_face_metadata") == [("gateway",)]


def test_memory_and_delegations(inst: _Instance) -> None:
    _migrate(inst)

    assert _values(inst.memory, "SELECT channel, content FROM memories") == [
        ("gateway", f"La foto está en {inst.new_path}")
    ]
    assert _values(inst.bg, "SELECT channel FROM bg_tasks") == [("gateway",)]


def test_destinations_scheduler(inst: _Instance) -> None:
    _migrate(inst)

    rows = dict(_values(inst.scheduler, "SELECT id, trigger_payload FROM scheduled_tasks"))
    assert json.loads(rows[1]) == {"target": "gateway:u1/s1", "text": "hola"}
    assert json.loads(rows[2])["output_channel"] == "gateway:u1"
    assert json.loads(rows[3]) == {"target": "telegram:42", "text": "x"}
    assert rows[4] == "no es json"


def test_moves_db_certificate_and_dirs(inst: _Instance) -> None:
    _migrate(inst)

    assert not (inst.data / "android.db").exists()
    assert inst.gateway_db.exists() and (inst.data / "gateway.db-wal").exists()
    assert _values(inst.gateway_db, "SELECT ruta FROM ficheros") == [(inst.new_path,)]
    assert (inst.tls / "cert.pem").read_text() == "CERT", "mismo certificado: el pin no cambia"
    assert (inst.tls / "key.pem").read_text() == "KEY"
    assert not inst.old_ws.exists()
    assert Path(inst.new_path).read_bytes() == b"png"
    assert (inst.home / "users" / "gateway" / "u1.md").read_text() == "contexto"
    # Los digests ya no viven en ``mem/``: la migración no los renombra ni los toca.
    assert (inst.home / "mem" / "digest_dev_android_s1.md").read_text() == "digest"
    assert not (inst.home / "mem" / "digest_dev_gateway_s1.md").exists()
    assert (inst.home / "mem" / "digest_dev_telegram_42.md").exists()


def test_idempotent_and_only_summary(inst: _Instance, caplog) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        _migrate(inst)
        caplog.clear()
        _migrate(inst)

    assert not [r for r in caplog.records if r.name == _LOGGER and r.levelno >= logging.INFO]
    assert _values(inst.identity, "SELECT canal FROM vinculos WHERE id_externo = 'dev-1'") == [
        ("gateway",)
    ]


def test_target_occupied_does_not_overwrite_nor_rewritten_its_paths(
    inst: _Instance, caplog
) -> None:
    (inst.ws / "gateway").mkdir()
    (inst.ws / "gateway" / "otro.png").write_bytes(b"x")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _migrate(inst)

    assert (inst.old_ws / "abc.png").exists(), "no mueve sobre un destino con contenido"
    assert _values(inst.gateway_db, "SELECT ruta FROM ficheros") == [(inst.old_path,)]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(inst.old_ws) in m for m in warnings)


def test_target_empty_replaces(inst: _Instance) -> None:
    (inst.home / "users" / "gateway").mkdir(parents=True)

    _migrate(inst)

    assert (inst.home / "users" / "gateway" / "u1.md").exists()


def test_db_with_path_own_does_not_move(inst: _Instance) -> None:
    """Si la config fija ``db_filename``, esa ruta manda: no se mueve nada."""
    own = inst.data / "android.db"

    _migrate(inst, db_filename=str(own))

    assert own.exists() and not inst.gateway_db.exists()
    assert _values(own, "SELECT ruta FROM ficheros") == [(inst.new_path,)]


def test_without_old_data_does_nothing(home: Path, caplog) -> None:
    inst = _Instance(home)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        _migrate(inst)

    assert not [r for r in caplog.records if r.name == _LOGGER]
    assert not inst.gateway_db.exists()


# --- Lo que el verificador independiente encontró (probes convertidos en regresión) ---


@pytest.mark.parametrize("base", ["history", "memory", "scheduler", "identity"])
def test_database_corrupt_does_not_abort_startup(inst: _Instance, base: str, caplog) -> None:
    getattr(inst, base).write_bytes(b"no es una base" * 100)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        _migrate(inst)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(str(getattr(inst, base)) in m for m in errors)


def test_database_locked_does_not_abort_startup(inst: _Instance, caplog) -> None:
    with_ = sqlite3.connect(inst.scheduler, isolation_level=None, timeout=0)
    with_.execute("BEGIN EXCLUSIVE")
    try:
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            _migrate(inst)
    finally:
        with_.close()

    assert any(str(inst.scheduler) in r.getMessage() for r in caplog.records)
    assert _values(inst.identity, "SELECT canal FROM vinculos WHERE id_externo = 'dev-1'") == [
        ("gateway",)
    ]


def test_collision_key_does_not_leave_rest_database_without_migrate(
    inst: _Instance, caplog
) -> None:
    """Una fila ``gateway`` previa con la misma clave no frena el resto: la vieja queda
    (no se borra nada) y se avisa."""
    with_ = sqlite3.connect(inst.history)
    with_.execute("INSERT INTO agent_state VALUES ('dev', 'gateway', 's1', '{}', '2027')")
    with_.commit()
    with_.close()

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _migrate(inst)

    assert ("android",) not in _values(inst.history, "SELECT channel FROM history")
    assert sorted(_values(inst.history, "SELECT channel, updated_at FROM agent_state")) == [
        ("android", "2026"),
        ("gateway", "2027"),
    ]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("agent_state" in m for m in warnings)


def test_link_already_migrated_keeps_authenticating(inst: _Instance) -> None:
    with_ = sqlite3.connect(inst.identity)
    with_.execute("INSERT INTO vinculos VALUES ('gateway', 'dev-1', 'u1', '', '2026', NULL)")
    with_.commit()
    with_.close()

    _migrate(inst)

    assert ("gateway", "dev-1") in _values(inst.identity, "SELECT canal, id_externo FROM vinculos")


def test_workspace_per_symlink_rewrites_two_spellings(inst: _Instance, tmp_path) -> None:
    link = tmp_path / "link"
    link.symlink_to(inst.ws)
    with_ = sqlite3.connect(inst.history)
    with_.execute(
        "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
        "VALUES ('dev', 'user', ?, '2026', 'android', 's9')",
        (f"{link}/android/abc.png",),
    )
    with_.commit()
    with_.close()
    gc, agents = inst.configs()
    agents = [agents[0].model_copy(update={"workspace": WorkspaceConfig(path=str(link))})]

    migrate_android_channel_to_gateway(gc, agents, inst.home)

    assert _values(inst.history, "SELECT content FROM history WHERE chat_id = 's9'") == [
        (f"{link}/gateway/abc.png",)
    ]
