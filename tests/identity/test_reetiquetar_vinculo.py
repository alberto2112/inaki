"""Tests de ``ReetiquetarVinculoUseCase`` — ISM-8 (d), ISM-9, CI-3."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import OrigenToken, TokenDeRegistro, generar_token
from inaki.identity.domain.usuario import Usuario, Vinculo
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.reetiquetar import ReetiquetarVinculoUseCase
from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.identity import Rol
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.reetiquetar_identidad import ReetiquetarIdentidadUseCase
from inaki.shared.identity import IdentityScope

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
ORIGEN = IdentityScope("telegram", "123")
DESTINO = IdentityScope("user", "alberto")


class _Reetiquetador:
    """Implementa ``IReetiquetadorDeIdentidad`` registrando las llamadas."""

    def __init__(self, falla: bool = False) -> None:
        self.llamadas: list[tuple[str, IdentityScope, IdentityScope]] = []
        self.falla = falla

    async def reetiquetar(
        self, agent_id: str, origen: IdentityScope, destino: IdentityScope
    ) -> int:
        self.llamadas.append((agent_id, origen, destino))
        if self.falla:
            raise RuntimeError("memoria caída")
        return 0


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


async def _vincular(store: SqliteIdentityStore, canal="telegram", id_externo="123") -> Vinculo:
    await store.crear_usuario(
        Usuario(id="alberto", nombre="Alberto", rol=Rol.OPERATOR, creado_en=AHORA)
    )
    generado = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=generado.sha256,
            usuario_id="alberto",
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )
    _, vinculo = await store.canjear_atomico(generado.sha256, canal, id_externo, "x", AHORA)
    return vinculo


def _pendientes(store):
    return store.listar_pendientes_reetiquetado()


def _uc(store, reetiquetadores, users_dir) -> ReetiquetarVinculoUseCase:
    return ReetiquetarVinculoUseCase(
        reetiquetadores=reetiquetadores,
        users_dir=users_dir,
        store=store,
        reloj=lambda: AHORA,
    )


def _md(users_dir: Path, canal: str, id_: str, texto: str) -> Path:
    ruta = users_dir / canal / f"{id_}.md"
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(texto, encoding="utf-8")
    return ruta


async def test_mueve_users_md(store, tmp_path) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "contexto de alberto")
    vinculo = await _vincular(store)
    a1, a2 = _Reetiquetador(), _Reetiquetador()
    uc = _uc(store, {"a1": a1, "a2": a2}, users)

    assert await uc.execute(vinculo) is True

    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "contexto de alberto"
    assert not (users / "telegram" / "123.md").exists()
    assert a1.llamadas == [("a1", ORIGEN, DESTINO)]
    assert a2.llamadas == [("a2", ORIGEN, DESTINO)]
    assert await _pendientes(store) == []  # quedó marcado


async def test_destino_existe_no_pisa_y_loguea_error(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    origen = _md(users, "telegram", "123", "viejo")
    destino = _md(users, "user", "alberto", "ya había uno")
    uc = _uc(store, {"a1": _Reetiquetador()}, users)

    with caplog.at_level(logging.ERROR):
        await uc.execute(await _vincular(store))

    assert destino.read_text(encoding="utf-8") == "ya había uno"
    assert origen.read_text(encoding="utf-8") == "viejo"  # no se pierde
    errores = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errores) == 1
    assert str(origen) in errores[0] and str(destino) in errores[0]
    # Un conflicto de ficheros no se arregla reintentando: el vínculo queda hecho.
    assert await _pendientes(store) == []


async def test_falla_un_agente_deja_null(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    vinculo = await _vincular(store)
    ok, roto = _Reetiquetador(), _Reetiquetador(falla=True)
    uc = _uc(store, {"a1": roto, "a2": ok}, users)

    with caplog.at_level(logging.ERROR):
        assert await uc.execute(vinculo) is False

    # Un agente roto no frena a los demás ni al movimiento del contexto…
    assert ok.llamadas and (users / "user" / "alberto.md").exists()
    # …pero el vínculo queda pendiente para el reintento.
    assert [(v.canal, v.id_externo) for v in await _pendientes(store)] == [("telegram", "123")]
    assert any("a1" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


async def test_reintentar_completa_sin_duplicar(store, tmp_path) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    vinculo = await _vincular(store)
    a1 = _Reetiquetador(falla=True)
    a2 = _Reetiquetador()
    uc = _uc(store, {"a1": a1, "a2": a2}, users)
    await uc.execute(vinculo)
    assert await uc.reintentar_pendientes() == 0  # sigue fallando

    a1.falla = False
    assert await uc.reintentar_pendientes() == 1

    assert await _pendientes(store) == []
    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "ctx"
    # Ya completo: otro reintento no hace nada.
    llamadas = len(a1.llamadas) + len(a2.llamadas)
    assert await uc.reintentar_pendientes() == 0
    assert len(a1.llamadas) + len(a2.llamadas) == llamadas


async def test_idempotente(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    vinculo = await _vincular(store)
    uc = _uc(store, {"a1": _Reetiquetador()}, users)

    with caplog.at_level(logging.WARNING):
        assert await uc.execute(vinculo) is True
        assert await uc.execute(vinculo) is True

    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "ctx"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_sin_users_md_de_origen_no_es_error(store, tmp_path, caplog) -> None:
    uc = _uc(store, {"a1": _Reetiquetador()}, tmp_path / "users")

    with caplog.at_level(logging.WARNING):
        assert await uc.execute(await _vincular(store)) is True

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize(
    ("canal", "id_externo"),
    [("telegram", "../x"), ("tele/gram", "1"), ("telegram", "a\\b"), ("..", "1"), ("telegram", "")],
)
async def test_ruta_con_separadores_no_se_toca(store, tmp_path, caplog, canal, id_externo) -> None:
    users = tmp_path / "users"
    fuera = tmp_path / "x.md"
    fuera.write_text("no tocar", encoding="utf-8")
    vinculo = Vinculo(canal=canal, id_externo=id_externo, usuario_id="alberto")
    uc = _uc(store, {"a1": _Reetiquetador()}, users)

    with caplog.at_level(logging.ERROR):
        await uc.execute(vinculo)

    assert fuera.read_text(encoding="utf-8") == "no tocar"
    assert not (users / "user" / "alberto.md").exists()
    assert any(r.levelno == logging.ERROR for r in caplog.records)


# ── riesgos de la revisión adversarial de PR1 (SQLite real, un relabeler por agente) ──


class _FakeEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


def _entry(content: str, agent_id: str, scope: IdentityScope) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=[],
        agent_id=agent_id,
        channel=scope.channel,
        chat_id=scope.chat_id,
    )


def _real(tmp_path: Path, memory, agent_id: str, template: str):
    settings = MemorySettings(digest_size=5, digest_template=template)
    history = SQLiteHistoryStore(
        HistoryStoreSettings(db_filename=str(tmp_path / f"h_{agent_id}.db"))
    )
    digest = DigestWriter(memory, agent_id=agent_id, settings=settings)
    return (
        ReetiquetarIdentidadUseCase(
            history=history, memory=memory, digest=digest, settings=settings
        ),
        settings,
    )


async def test_digest_compartido_entre_agentes_se_recupera_al_reintentar(store, tmp_path) -> None:
    """Dos agentes con la MISMA plantilla de digest (sin placeholder de agente).

    El reetiquetador del primer agente borra el digest de origen que el segundo aún
    lee. Si el segundo falla queda sin digest de origen, pero sus recuerdos siguen en
    el scope de origen y el reintento los mueve y regenera el digest de destino.
    """
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    plantilla = str(tmp_path / "digest" / "{channel}_{chat_id}.md")
    uc_a1, settings = _real(tmp_path, memory, "a1", plantilla)
    uc_a2, _ = _real(tmp_path, memory, "a2", plantilla)
    await memory.store(_entry("a1 sabe del mate", "a1", ORIGEN))
    await memory.store(_entry("a2 sabe del cafe", "a2", ORIGEN))
    viejo = settings.resolved_digest_path("a1", *ORIGEN)
    viejo.parent.mkdir(parents=True, exist_ok=True)
    viejo.write_text("digest viejo compartido", encoding="utf-8")

    class _A2Roto:
        fallar = True

        async def reetiquetar(self, agent_id, origen, destino) -> int:
            if self.fallar:
                raise RuntimeError("a2 caído")
            return await uc_a2.reetiquetar(agent_id, origen, destino)

    a2 = _A2Roto()
    vinculo = await _vincular(store)
    uc = _uc(store, {"a1": uc_a1, "a2": a2}, tmp_path / "users")

    assert await uc.execute(vinculo) is False
    # a1 borró el digest de origen compartido: a2 (aún sin reetiquetar) no lo tiene.
    assert not viejo.exists()
    assert await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")

    a2.fallar = False
    assert await uc.reintentar_pendientes() == 1

    assert await memory.get_recent(5, agent_id="a2", channel="user", chat_id="alberto")
    assert not await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")
    assert settings.resolved_digest_path("a1", *DESTINO).exists()


async def test_recuerdo_tardio_de_consolidacion_en_vuelo_se_recupera_re_ejecutando(
    store, tmp_path
) -> None:
    """Una consolidación en vuelo escribe bajo el scope viejo DESPUÉS del reetiquetado.

    ``reintentar_pendientes`` no lo ve (el vínculo ya está marcado), pero ``execute``
    es idempotente: volver a correrlo sobre el vínculo mueve el recuerdo tardío.
    """
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    uc_a1, _ = _real(tmp_path, memory, "a1", str(tmp_path / "d" / "{channel}_{chat_id}.md"))
    vinculo = await _vincular(store)
    uc = _uc(store, {"a1": uc_a1}, tmp_path / "users")
    assert await uc.execute(vinculo) is True

    await memory.store(_entry("llegó tarde", "a1", ORIGEN))  # consolidación en vuelo
    assert await uc.reintentar_pendientes() == 0  # no hay pendientes: no se entera
    assert await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")

    assert await uc.execute(vinculo) is True  # re-ejecución manual / barrido

    assert not await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")
    assert await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
