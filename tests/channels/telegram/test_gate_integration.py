"""Compuerta de Telegram de punta a punta contra almacenes reales — UM-6, ISM-8, CI-12, UID-14.

Reales: ``identity.db``, ``history.db`` y la DB de memoria (SQLite en ``tmp_path``),
``TelegramGate``, ``IdentifyUseCase``, ``RelabelLinkUseCase``, el
reetiquetador de memoria por agente (``build_relabeler``) y el ``ChannelRouter``
(``ChannelDelivery``). Falsos: el ``Update`` de Telegram y el outbound que sustituye al bot.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.identity_gate import TelegramGate
from inaki.config import AgentConfig
from inaki.identity.adapters.delivery_by_channel import ChannelDelivery
from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import TokenOrigin, RegistrationToken, generate_token
from inaki.identity.domain.user import User
from inaki.identity.rate_limit import RedemptionLimiter
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.identify import IdentifyUseCase
from inaki.identity.use_cases.relabel import RelabelLinkUseCase
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.channel_router import ChannelRouter
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.wiring import build_digest_writer, build_history_store, build_relabeler
from inaki.shared.identity import IdentityScope

AGENT_ID = "inaki"
NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class _Embedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


class _FakeBot(IChannelOutbound):
    """Registra lo que el router le entrega por el canal ``telegram``."""

    channel_name = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    def capabilities(self) -> set[OutboundKind]:
        return {OutboundKind.TEXT}

    async def send(self, *, chat_id, kind, text=None, record_history=True, **_) -> None:
        self.sent.append((chat_id, text or "", record_history))


def _update(user_id: int, text: str) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_user.username = "beto"
    update.effective_user.first_name = "Beto"
    update.effective_chat.type = "private"
    update.effective_chat.id = user_id
    update.effective_chat.send_message = AsyncMock()
    update.message.text = text
    update.message.delete = AsyncMock()
    return update


async def _token(store: SqliteIdentityStore, user_id: str) -> str:
    generated = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=generated.sha256,
            user_id=user_id,
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )
    return generated.display()


async def test_redemption_relabels_and_warns_other_door(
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
    relabeler = build_relabeler(
        cfg, memory=memory, history=history, digest=build_digest_writer(cfg, memory)
    )
    users_dir = tmp_path / "users"
    linker = RelabelLinkUseCase(
        relabelers={AGENT_ID: relabeler},
        users_dir=users_dir,
        store=store,
        clock=lambda: NOW,
    )

    # --- entrega real por el router hacia un bot falso ---------------------
    bot = _FakeBot()
    registry = ChannelOutboundRegistry()
    registry.register(bot)
    router = ChannelRouter(resolve_outbounds=lambda agent_id: registry)
    gate = IdentifyUseCase(
        store=store,
        limiter=RedemptionLimiter(max_failed=5),
        relabeler=linker,
        delivery=ChannelDelivery(router),
        clock=lambda: NOW,
    )
    identity_gate = TelegramGate(gate=gate, auth=TelegramAuth(()), agent_id=AGENT_ID)

    # --- el usuario ya tiene una puerta (telegram:1) ------------------------
    await store.create_user(
        User(id="alberto", name="Alberto", role=UserRole.OPERATOR, created_at=NOW)
    )
    first = _update(1, await _token(store, "alberto"))
    await identity_gate.admit(first)
    assert bot.sent == []  # el primer vínculo no avisa a nadie

    # --- el chat 7 (aún sin vincular) ya tenía historial, recuerdos y contexto -----
    old = IdentityScope("telegram", "7")
    await memory.store(
        MemoryEntry(
            content="le gusta el mate",
            embedding=[0.1] * 384,
            relevance=0.9,
            tags=[],
            agent_id=AGENT_ID,
            channel=old.channel,
            chat_id=old.chat_id,
        )
    )
    old_md = users_dir / "telegram" / "7.md"
    old_md.parent.mkdir(parents=True)
    old_md.write_text("contexto de alberto", encoding="utf-8")
    messages_before = len(await history.load_full(AGENT_ID))

    # --- canje desde la puerta nueva, por la compuerta real ------------------
    new = _update(7, await _token(store, "alberto"))
    assert await identity_gate.admit(new) is None  # el token no es un turno
    new.effective_chat.send_message.assert_awaited_once_with("Hola, Alberto")

    # recuerdos y contexto pasaron a la identidad del usuario
    target = IdentityScope("user", "alberto")
    assert [
        e.content
        for e in await memory.get_recent(5, agent_id=AGENT_ID, channel="user", chat_id="alberto")
    ] == ["le gusta el mate"]
    assert not await memory.get_recent(5, agent_id=AGENT_ID, channel="telegram", chat_id="7")
    assert (users_dir / "user" / "alberto.md").read_text(encoding="utf-8") == "contexto de alberto"
    assert not old_md.exists()
    assert await history.load_identity(AGENT_ID, "telegram", "7") == target
    # el vínculo quedó marcado como reetiquetado
    assert await store.list_pending_relabel() == []

    # la OTRA puerta recibe el aviso, y solo ella, sin dejar rastro en el historial
    assert len(bot.sent) == 1
    chat_id, text, record_history = bot.sent[0]
    assert chat_id == "1"
    assert "telegram" in text and "@beto" in text
    assert record_history is False
    assert len(await history.load_full(AGENT_ID)) == messages_before
