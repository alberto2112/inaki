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
from inaki.app.migracion_canal_gateway import migrar_canal_android_a_gateway
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.ficheros import _ESQUEMA as _ESQUEMA_FICHEROS
from inaki.config import ChatHistoryConfig, MemoriesConfig
from inaki.config.home import set_inaki_home
from inaki.config.schema.identity import IdentityConfig
from inaki.config.schema.scheduler import SchedulerConfig
from inaki.config.schema.workspace import WorkspaceConfig
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as _SCHEMA_IDENTIDAD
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
    con = sqlite3.connect(path)
    for sentencia in ddl:
        con.executescript(sentencia)
    return con


def _valores(path: Path, sql: str) -> list[tuple]:
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


class _Instancia:
    """Una instancia con datos del canal viejo en todos los almacenes."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.data = home / "data"
        self.ws = home / "ws"
        self.identity = self.data / "identity.db"
        self.scheduler = self.data / "scheduler.db"
        self.history = self.data / "history.db"
        self.memoria = self.data / "inaki.db"
        self.bg = self.data / "background_tasks.db"
        self.gateway_db = self.data / "gateway.db"
        self.tls = self.data / "gateway_tls"
        self.ws_viejo = self.ws / "android"
        self.ruta_vieja = str(self.ws_viejo / "abc.png")
        self.ruta_nueva = str(self.ws / "gateway" / "abc.png")

    def poblar(self) -> None:
        con = _db(self.identity, _SCHEMA_IDENTIDAD)
        con.execute(
            "INSERT INTO usuarios VALUES ('u1', 'Ana', 'operador', NULL, '2026-01-01', NULL)"
        )
        con.execute("INSERT INTO vinculos VALUES ('android', 'dev-1', 'u1', '', '2026', NULL)")
        con.execute("INSERT INTO vinculos VALUES ('telegram', '42', 'u1', '', '2026', NULL)")
        con.commit()
        con.close()

        con = _db(
            self.history,
            _CREATE_HISTORY,
            _CREATE_STATE_TABLE,
            _CREATE_IDENTITY_TABLE,
            _CREATE_FACES,
        )
        con.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
            "VALUES ('dev', 'user', ?, '2026', 'android', 's1')",
            (f"@image abc.png at {self.ruta_vieja}",),
        )
        con.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
            "VALUES ('dev', 'user', 'hola', '2026', 'telegram', '42')"
        )
        con.execute("INSERT INTO agent_state VALUES ('dev', 'android', 's1', '{}', '2026')")
        con.execute(
            "INSERT INTO conversation_identity VALUES ('dev', 'android', 's1', 'user', 'u1')"
        )
        con.execute(
            "INSERT INTO conversation_identity VALUES ('dev', 'android', 's2', 'android', 's2')"
        )
        con.execute(
            "INSERT INTO message_face_metadata VALUES (1, 'dev', 'android', 's1', '[]', x'00', '2026')"
        )
        con.commit()
        con.close()

        con = _db(self.memoria, _CREATE_MEMORIES)
        con.execute(
            "INSERT INTO memories (id, content, relevance, tags, created_at, agent_id, channel, "
            "chat_id) VALUES ('m1', ?, 1.0, '[]', '2026', 'dev', 'android', 's1')",
            (f"La foto está en {self.ruta_vieja}",),
        )
        con.commit()
        con.close()

        con = _db(self.bg, _SCHEMA_TASKS)
        con.execute(
            "INSERT INTO bg_tasks (caller_agent_id, target_agent_id, prompt, channel, chat_id, "
            "max_iterations, timeout_seconds, status, created_at) "
            "VALUES ('dev', 'sub', 'p', 'android', 's1', 5, 60, 'done', '2026')"
        )
        con.commit()
        con.close()

        con = _db(self.scheduler, _CREATE_TASKS_TABLE)
        for i, payload in enumerate(
            (
                {"target": "android:u1/s1", "text": "hola"},
                {"agent_id": "dev", "prompt": "p", "output_channel": "android:u1"},
                {"target": "telegram:42", "text": "x"},
                "no es json",
            )
        ):
            con.execute(
                "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, "
                "trigger_payload, schedule, created_at) VALUES (?, 't', 'oneshot', 'x', ?, "
                "'s', '2026')",
                (i + 1, payload if isinstance(payload, str) else json.dumps(payload)),
            )
        con.commit()
        con.close()

        viejo_db = self.data / "android.db"
        con = _db(viejo_db, *_ESQUEMA_FICHEROS)
        con.execute(
            "INSERT INTO ficheros (file_id, usuario_id, session_id, agent_id, ruta, nombre, mime, "
            "sha256, tamano, creado) VALUES ('f1', 'u1', 's1', 'dev', ?, 'abc.png', 'image/png', "
            "'h', 3, '2026')",
            (self.ruta_vieja,),
        )
        con.commit()
        con.close()
        (self.data / "android.db-wal").write_bytes(b"")

        (self.data / "android_tls").mkdir()
        (self.data / "android_tls" / "cert.pem").write_text("CERT")
        (self.data / "android_tls" / "key.pem").write_text("KEY")

        self.ws_viejo.mkdir(parents=True)
        (self.ws_viejo / "abc.png").write_bytes(b"png")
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
        agente = agent_cfg("dev", channels={"gateway": {}}).model_copy(
            update={
                "memories": MemoriesConfig(db_filename=str(self.memoria)),
                "chat_history": ChatHistoryConfig(db_filename=str(self.history)),
                "workspace": WorkspaceConfig(path=str(self.ws)),
            }
        )
        return gc, [agente]


@pytest.fixture
def inst(home: Path) -> _Instancia:
    instancia = _Instancia(home)
    instancia.poblar()
    return instancia


def _migrar(inst: _Instancia, **listener: Any) -> None:
    gc, agentes = inst.configs(**listener)
    migrar_canal_android_a_gateway(gc, agentes, inst.home)


def test_el_vinculo_del_dispositivo_pasa_a_gateway(inst: _Instancia) -> None:
    _migrar(inst)

    assert sorted(_valores(inst.identity, "SELECT canal, id_externo FROM vinculos")) == [
        ("gateway", "dev-1"),
        ("telegram", "42"),
    ]


def test_historial_estado_e_identidad_de_conversacion(inst: _Instancia) -> None:
    _migrar(inst)

    assert sorted(_valores(inst.history, "SELECT channel, content FROM history")) == [
        ("gateway", f"@image abc.png at {inst.ruta_nueva}"),
        ("telegram", "hola"),
    ]
    assert _valores(inst.history, "SELECT channel FROM agent_state") == [("gateway",)]
    assert sorted(
        _valores(
            inst.history, "SELECT channel, chat_id, identity_channel FROM conversation_identity"
        )
    ) == [("gateway", "s1", "user"), ("gateway", "s2", "gateway")]
    assert _valores(inst.history, "SELECT channel FROM message_face_metadata") == [("gateway",)]


def test_memoria_y_delegaciones(inst: _Instancia) -> None:
    _migrar(inst)

    assert _valores(inst.memoria, "SELECT channel, content FROM memories") == [
        ("gateway", f"La foto está en {inst.ruta_nueva}")
    ]
    assert _valores(inst.bg, "SELECT channel FROM bg_tasks") == [("gateway",)]


def test_destinos_del_scheduler(inst: _Instancia) -> None:
    _migrar(inst)

    filas = dict(_valores(inst.scheduler, "SELECT id, trigger_payload FROM scheduled_tasks"))
    assert json.loads(filas[1]) == {"target": "gateway:u1/s1", "text": "hola"}
    assert json.loads(filas[2])["output_channel"] == "gateway:u1"
    assert json.loads(filas[3]) == {"target": "telegram:42", "text": "x"}
    assert filas[4] == "no es json"


def test_mueve_la_db_el_certificado_y_las_carpetas(inst: _Instancia) -> None:
    _migrar(inst)

    assert not (inst.data / "android.db").exists()
    assert inst.gateway_db.exists() and (inst.data / "gateway.db-wal").exists()
    assert _valores(inst.gateway_db, "SELECT ruta FROM ficheros") == [(inst.ruta_nueva,)]
    assert (inst.tls / "cert.pem").read_text() == "CERT", "mismo certificado: el pin no cambia"
    assert (inst.tls / "key.pem").read_text() == "KEY"
    assert not inst.ws_viejo.exists()
    assert Path(inst.ruta_nueva).read_bytes() == b"png"
    assert (inst.home / "users" / "gateway" / "u1.md").read_text() == "contexto"
    assert (inst.home / "mem" / "digest_dev_gateway_s1.md").read_text() == "digest"
    assert (inst.home / "mem" / "digest_dev_telegram_42.md").exists()


def test_idempotente_y_un_solo_resumen(inst: _Instancia, caplog) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        _migrar(inst)
        caplog.clear()
        _migrar(inst)

    assert not [r for r in caplog.records if r.name == _LOGGER and r.levelno >= logging.INFO]
    assert _valores(inst.identity, "SELECT canal FROM vinculos WHERE id_externo = 'dev-1'") == [
        ("gateway",)
    ]


def test_un_destino_ocupado_no_se_pisa_ni_se_reescriben_sus_rutas(inst: _Instancia, caplog) -> None:
    (inst.ws / "gateway").mkdir()
    (inst.ws / "gateway" / "otro.png").write_bytes(b"x")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _migrar(inst)

    assert (inst.ws_viejo / "abc.png").exists(), "no mueve sobre un destino con contenido"
    assert _valores(inst.gateway_db, "SELECT ruta FROM ficheros") == [(inst.ruta_vieja,)]
    avisos = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(inst.ws_viejo) in m for m in avisos)


def test_un_destino_vacio_se_reemplaza(inst: _Instancia) -> None:
    (inst.home / "users" / "gateway").mkdir(parents=True)

    _migrar(inst)

    assert (inst.home / "users" / "gateway" / "u1.md").exists()


def test_una_db_con_ruta_propia_no_se_mueve(inst: _Instancia) -> None:
    """Si la config fija ``db_filename``, esa ruta manda: no se mueve nada."""
    propia = inst.data / "android.db"

    _migrar(inst, db_filename=str(propia))

    assert propia.exists() and not inst.gateway_db.exists()
    assert _valores(propia, "SELECT ruta FROM ficheros") == [(inst.ruta_nueva,)]


def test_sin_datos_viejos_no_hace_nada(home: Path, caplog) -> None:
    inst = _Instancia(home)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        _migrar(inst)

    assert not [r for r in caplog.records if r.name == _LOGGER]
    assert not inst.gateway_db.exists()


# --- Lo que el verificador independiente encontró (probes convertidos en regresión) ---


@pytest.mark.parametrize("base", ["history", "memoria", "scheduler", "identity"])
def test_una_base_corrupta_no_aborta_el_arranque(inst: _Instancia, base: str, caplog) -> None:
    getattr(inst, base).write_bytes(b"no es una base" * 100)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        _migrar(inst)

    errores = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(str(getattr(inst, base)) in m for m in errores)


def test_una_base_bloqueada_no_aborta_el_arranque(inst: _Instancia, caplog) -> None:
    con = sqlite3.connect(inst.scheduler, isolation_level=None, timeout=0)
    con.execute("BEGIN EXCLUSIVE")
    try:
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            _migrar(inst)
    finally:
        con.close()

    assert any(str(inst.scheduler) in r.getMessage() for r in caplog.records)
    assert _valores(inst.identity, "SELECT canal FROM vinculos WHERE id_externo = 'dev-1'") == [
        ("gateway",)
    ]


def test_un_choque_de_clave_no_deja_el_resto_de_la_base_sin_migrar(
    inst: _Instancia, caplog
) -> None:
    """Una fila ``gateway`` previa con la misma clave no frena el resto: la vieja queda
    (no se borra nada) y se avisa."""
    con = sqlite3.connect(inst.history)
    con.execute("INSERT INTO agent_state VALUES ('dev', 'gateway', 's1', '{}', '2027')")
    con.commit()
    con.close()

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _migrar(inst)

    assert ("android",) not in _valores(inst.history, "SELECT channel FROM history")
    assert sorted(_valores(inst.history, "SELECT channel, updated_at FROM agent_state")) == [
        ("android", "2026"),
        ("gateway", "2027"),
    ]
    avisos = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("agent_state" in m for m in avisos)


def test_un_vinculo_ya_migrado_sigue_autenticando(inst: _Instancia) -> None:
    con = sqlite3.connect(inst.identity)
    con.execute("INSERT INTO vinculos VALUES ('gateway', 'dev-1', 'u1', '', '2026', NULL)")
    con.commit()
    con.close()

    _migrar(inst)

    assert ("gateway", "dev-1") in _valores(inst.identity, "SELECT canal, id_externo FROM vinculos")


def test_un_workspace_por_symlink_reescribe_las_dos_grafias(inst: _Instancia, tmp_path) -> None:
    link = tmp_path / "link"
    link.symlink_to(inst.ws)
    con = sqlite3.connect(inst.history)
    con.execute(
        "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
        "VALUES ('dev', 'user', ?, '2026', 'android', 's9')",
        (f"{link}/android/abc.png",),
    )
    con.commit()
    con.close()
    gc, agentes = inst.configs()
    agentes = [agentes[0].model_copy(update={"workspace": WorkspaceConfig(path=str(link))})]

    migrar_canal_android_a_gateway(gc, agentes, inst.home)

    assert _valores(inst.history, "SELECT content FROM history WHERE chat_id = 's9'") == [
        (f"{link}/gateway/abc.png",)
    ]
