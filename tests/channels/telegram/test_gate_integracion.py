"""Compuerta de Telegram de punta a punta contra almacenes reales — UM-6, ISM-8, CI-12, UID-14.

Reales: ``identity.db``, ``history.db`` y la DB de memoria (SQLite en ``tmp_path``),
``CompuertaTelegram``, ``IdentificarUseCase``, ``ReetiquetarVinculoUseCase``, el
reetiquetador de memoria por agente (``build_reetiquetador``) y el ``ChannelRouter``
(``EntregaPorCanal``). Falsos: el ``Update`` de Telegram y el outbound que sustituye al bot.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.compuerta import CompuertaTelegram
from inaki.config import AgentConfig
from inaki.identity.adapters.entrega_por_canal import EntregaPorCanal
from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import OrigenToken, TokenDeRegistro, generar_token
from inaki.identity.domain.usuario import Usuario
from inaki.identity.rate_limit import LimitadorDeCanjes
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.identificar import IdentificarUseCase
from inaki.identity.use_cases.reetiquetar import ReetiquetarVinculoUseCase
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.channel_router import ChannelRouter
from inaki.kernel.domain.identity import Rol
from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.wiring import build_digest_writer, build_history_store, build_reetiquetador
from inaki.shared.identity import IdentityScope

AGENT_ID = "inaki"
AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class _Embedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


class _BotFalso(IChannelOutbound):
    """Registra lo que el router le entrega por el canal ``telegram``."""

    channel_name = "telegram"

    def __init__(self) -> None:
        self.enviados: list[tuple[str, str, bool]] = []

    def capabilities(self) -> set[OutboundKind]:
        return {OutboundKind.TEXT}

    async def send(self, *, chat_id, kind, text=None, record_history=True, **_) -> None:
        self.enviados.append((chat_id, text or "", record_history))


def _update(user_id: int, texto: str) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_user.username = "beto"
    update.effective_user.first_name = "Beto"
    update.effective_chat.type = "private"
    update.effective_chat.id = user_id
    update.effective_chat.send_message = AsyncMock()
    update.message.text = texto
    update.message.delete = AsyncMock()
    return update


async def _token(store: SqliteIdentityStore, usuario_id: str) -> str:
    generado = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=generado.sha256,
            usuario_id=usuario_id,
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )
    return generado.mostrar()


async def test_canje_reetiqueta_y_avisa_otra_puerta(
    tmp_path: Path, agent_config: AgentConfig
) -> None:
    # --- almacenes reales -------------------------------------------------
    store = SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))
    cfg = agent_config.model_copy(
        update={
            "id": AGENT_ID,
            "memories": agent_config.memories.model_copy(
                update={
                    "db_filename": str(tmp_path / "mem.db"),
                    "digest_filename": str(tmp_path / "digest" / "{channel}_{chat_id}.md"),
                }
            ),
            "chat_history": agent_config.chat_history.model_copy(
                update={"db_filename": str(tmp_path / "history.db")}
            ),
        }
    )
    memory = SQLiteMemoryRepository(cfg.memories.db_filename, _Embedder())
    history = build_history_store(cfg)
    reetiquetador = build_reetiquetador(
        cfg, memory=memory, history=history, digest=build_digest_writer(cfg, memory)
    )
    users_dir = tmp_path / "users"
    vinculador = ReetiquetarVinculoUseCase(
        reetiquetadores={AGENT_ID: reetiquetador},
        users_dir=users_dir,
        store=store,
        reloj=lambda: AHORA,
    )

    # --- entrega real por el router hacia un bot falso ---------------------
    bot = _BotFalso()
    registro = ChannelOutboundRegistry()
    registro.register(bot)
    router = ChannelRouter(resolve_outbounds=lambda agent_id: registro)
    gate = IdentificarUseCase(
        store=store,
        limitador=LimitadorDeCanjes(maximo_fallidos=5),
        reetiquetador=vinculador,
        entrega=EntregaPorCanal(router),
        reloj=lambda: AHORA,
    )
    compuerta = CompuertaTelegram(gate=gate, auth=TelegramAuth(()), agent_id=AGENT_ID)

    # --- el usuario ya tiene una puerta (telegram:1) ------------------------
    await store.crear_usuario(
        Usuario(id="alberto", nombre="Alberto", rol=Rol.OPERATOR, creado_en=AHORA)
    )
    primera = _update(1, await _token(store, "alberto"))
    await compuerta.admitir(primera)
    assert bot.enviados == []  # el primer vínculo no avisa a nadie

    # --- el chat 7 (aún sin vincular) ya tenía historial, recuerdos y contexto -----
    viejo = IdentityScope("telegram", "7")
    await memory.store(
        MemoryEntry(
            content="le gusta el mate",
            embedding=[0.1] * 384,
            relevance=0.9,
            tags=[],
            agent_id=AGENT_ID,
            channel=viejo.channel,
            chat_id=viejo.chat_id,
        )
    )
    md_viejo = users_dir / "telegram" / "7.md"
    md_viejo.parent.mkdir(parents=True)
    md_viejo.write_text("contexto de alberto", encoding="utf-8")
    mensajes_antes = len(await history.load_full(AGENT_ID))

    # --- canje desde la puerta nueva, por la compuerta real ------------------
    nueva = _update(7, await _token(store, "alberto"))
    assert await compuerta.admitir(nueva) is None  # el token no es un turno
    nueva.effective_chat.send_message.assert_awaited_once_with("Hola, Alberto")

    # recuerdos y contexto pasaron a la identidad del usuario
    destino = IdentityScope("user", "alberto")
    assert [
        e.content
        for e in await memory.get_recent(5, agent_id=AGENT_ID, channel="user", chat_id="alberto")
    ] == ["le gusta el mate"]
    assert not await memory.get_recent(5, agent_id=AGENT_ID, channel="telegram", chat_id="7")
    assert (users_dir / "user" / "alberto.md").read_text(encoding="utf-8") == "contexto de alberto"
    assert not md_viejo.exists()
    assert await history.load_identity(AGENT_ID, "telegram", "7") == destino
    # el vínculo quedó marcado como reetiquetado
    assert await store.listar_pendientes_reetiquetado() == []

    # la OTRA puerta recibe el aviso, y solo ella, sin dejar rastro en el historial
    assert len(bot.enviados) == 1
    chat_id, texto, record_history = bot.enviados[0]
    assert chat_id == "1"
    assert "telegram" in texto and "@beto" in texto
    assert record_history is False
    assert len(await history.load_full(AGENT_ID)) == mensajes_antes
