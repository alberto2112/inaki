"""
Unit tests para TelegramBot._announce_back_online.

Cuando el daemon estuvo caído, Telegram acumula los updates no confirmados.
Reproducir un turno de LLM por cada uno dispararía hasta 256 turnos concurrentes
(``concurrent_updates``) sin rate-limit global del provider — ráfaga capaz de
degradar el servicio en cada reinicio. En vez de eso, al arrancar (hook
``post_init``) el bot solo avisa 'online' (cero LLM) a cada chat PRIVADO
vinculado que le escribió mientras dormía, y deja que el usuario reenvíe.

Coverage:
- Un chat con varios mensajes pendientes → un solo aviso (deduplicado).
- Varios chats privados → un aviso a cada uno.
- Grupos excluidos (anunciarse ahí sería ruido para los miembros).
- Privado no vinculado (o revocado) → no recibe aviso.
- Vinculado sin el agente permitido → no recibe aviso.
- El texto es ``BACK_ONLINE_NOTICE`` (universal, solo emojis).
- Se confirma el offset del último pendiente (el updater no los re-entrega).
- Cola vacía → no avisa ni confirma offset.
- Excepción de red al drenar no aborta el arranque.
- Un chat que falla al enviar no impide avisar a los demás.
- Throttle: envío uno a uno espaciado 1s (entre envíos), 1 chat no espera.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.channels.telegram.bot import BACK_ONLINE_NOTICE, TelegramBot
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from tests.channels.telegram.conftest import ANA

# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fast_throttle():
    """Anula la espera real de 1s entre avisos para que los tests no duerman."""
    with patch("inaki.channels.telegram.bot.BACK_ONLINE_NOTICE_DELAY_SEC", 0):
        yield


_AGENT = "inaki"  # el id que ``make_bot`` le da al agente


@pytest.fixture
def make_notice_bot(make_bot, fake_identity_gate):
    """``make(vinculados=(7, ...))`` → bot cuyo gate vincula esos ``user.id`` (resto: no vinculado)."""

    def _make(linked: tuple[int, ...] = (7,)) -> TelegramBot:
        for uid in linked:
            fake_identity_gate.register("telegram", str(uid), ANA)
        bot, _ports = make_bot()
        return bot

    return _make


def _upd(
    update_id: int,
    chat_id: int,
    *,
    user_id: int = 7,
    chat_type: str = "private",
) -> SimpleNamespace:
    """Update de Telegram falso con los campos que lee el aviso de arranque."""
    return SimpleNamespace(
        update_id=update_id,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id),
    )


def _fake_app(pending: list) -> MagicMock:
    """App falsa: get_updates devuelve ``pending`` y luego [] (confirmación de offset)."""
    app = MagicMock()
    app.bot.get_updates = AsyncMock(side_effect=[list(pending), []])
    app.bot.send_message = AsyncMock()
    return app


def _warned(app: MagicMock) -> list[int]:
    return sorted(call.kwargs["chat_id"] for call in app.bot.send_message.await_args_list)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_one_warning_per_chat_with_several_messages(make_notice_bot):
    """Tres mensajes del mismo chat → un solo aviso (deduplicado)."""
    bot = make_notice_bot()
    app = _fake_app([_upd(1, 100), _upd(2, 100), _upd(3, 100)])

    await bot._announce_back_online(app)

    assert _warned(app) == [100]


async def test_warns_each_private_chat(make_notice_bot):
    """Cada chat privado distinto recibe su aviso."""
    bot = make_notice_bot((7, 8))
    app = _fake_app([_upd(1, 100), _upd(2, 200, user_id=8)])

    await bot._announce_back_online(app)

    assert _warned(app) == [100, 200]


async def test_excludes_groups(make_notice_bot):
    """Un grupo con actividad pendiente NO recibe aviso; el privado sí."""
    bot = make_notice_bot()
    app = _fake_app([_upd(1, -555, chat_type="supergroup"), _upd(2, 100, chat_type="private")])

    await bot._announce_back_online(app)

    assert _warned(app) == [100]


async def test_warning_only_to_linked_non_revoked(make_notice_bot, fake_identity_gate):
    """Un remitente sin vínculo (nunca vinculado, o revocado) no recibe aviso."""
    bot = make_notice_bot((7, 8))
    fake_identity_gate._gates.pop(("telegram", "8"))  # revocado: el gate ya no lo resuelve
    app = _fake_app([_upd(1, 100, user_id=7), _upd(2, 200, user_id=8), _upd(3, 300, user_id=42)])

    await bot._announce_back_online(app)

    assert _warned(app) == [100]


async def test_warning_skips_disallowed_agent(make_notice_bot, fake_identity_gate):
    """Un vinculado cuyos agentes permitidos no incluyen a este agente no recibe aviso."""
    bot = make_notice_bot((7,))
    restricted = ResolvedUser(user_id="r", name="R", role=UserRole.GUEST, agents=("otro",))
    allowed = ResolvedUser(user_id="p", name="P", role=UserRole.GUEST, agents=(_AGENT,))
    fake_identity_gate.register("telegram", "8", restricted)
    fake_identity_gate.register("telegram", "9", allowed)
    app = _fake_app([_upd(1, 100), _upd(2, 200, user_id=8), _upd(3, 300, user_id=9)])

    await bot._announce_back_online(app)

    assert _warned(app) == [100, 300]


async def test_warning_text_is_universal(make_notice_bot):
    """El aviso usa BACK_ONLINE_NOTICE (solo emojis, sin idioma)."""
    bot = make_notice_bot()
    app = _fake_app([_upd(1, 100)])

    await bot._announce_back_online(app)

    assert app.bot.send_message.await_args.kwargs["text"] == BACK_ONLINE_NOTICE


async def test_confirms_offset_of_last_pending(make_notice_bot):
    """La segunda llamada a get_updates confirma offset = último update_id + 1."""
    bot = make_notice_bot()
    app = _fake_app([_upd(5, 100), _upd(9, 100)])

    await bot._announce_back_online(app)

    assert app.bot.get_updates.await_count == 2
    assert app.bot.get_updates.await_args_list[1].kwargs["offset"] == 10


async def test_empty_queue_does_not_warn(make_notice_bot):
    """Sin pendientes: no avisa y no confirma offset (una sola llamada)."""
    bot = make_notice_bot()
    app = MagicMock()
    app.bot.get_updates = AsyncMock(return_value=[])
    app.bot.send_message = AsyncMock()

    await bot._announce_back_online(app)

    app.bot.send_message.assert_not_awaited()
    assert app.bot.get_updates.await_count == 1


async def test_exception_in_get_updates_does_not_abort_startup(make_notice_bot):
    """Si get_updates falla (red caída), no propaga y no avisa."""
    bot = make_notice_bot()
    app = MagicMock()
    app.bot.get_updates = AsyncMock(side_effect=RuntimeError("telegram down"))
    app.bot.send_message = AsyncMock()

    await bot._announce_back_online(app)  # no debe levantar

    app.bot.send_message.assert_not_awaited()


async def test_failing_chat_does_not_abort_the_others(make_notice_bot):
    """Si el envío a un chat falla (bloqueado/borrado), los demás se intentan igual."""
    bot = make_notice_bot((7, 8))
    app = _fake_app([_upd(1, 100), _upd(2, 200, user_id=8)])
    app.bot.send_message = AsyncMock(side_effect=[RuntimeError("blocked"), None])

    await bot._announce_back_online(app)  # no debe levantar

    assert app.bot.send_message.await_count == 2


async def test_throttle_between_sends(make_notice_bot):
    """N chats → N-1 esperas (el sleep va entre envíos, no después del último)."""
    bot = make_notice_bot((7, 8, 9))
    app = _fake_app([_upd(1, 100), _upd(2, 200, user_id=8), _upd(3, 300, user_id=9)])

    with patch("inaki.channels.telegram.bot.asyncio.sleep", new=AsyncMock()) as mock_sleep:
        await bot._announce_back_online(app)

    assert app.bot.send_message.await_count == 3
    assert mock_sleep.await_count == 2


async def test_single_chat_does_not_wait(make_notice_bot):
    """Un único chat no agrega latencia de throttle al arranque."""
    bot = make_notice_bot()
    app = _fake_app([_upd(1, 100)])

    with patch("inaki.channels.telegram.bot.asyncio.sleep", new=AsyncMock()) as mock_sleep:
        await bot._announce_back_online(app)

    app.bot.send_message.assert_awaited_once()
    mock_sleep.assert_not_awaited()


async def test_identity_db_down_does_not_abort_startup(make_notice_bot, fake_identity_gate, caplog):
    """Si resolver la identidad falla (``identity.db`` bloqueada), el arranque sigue: ese
    chat no recibe aviso, los demás sí, y queda un ERROR que nombra lo que se perdió."""
    import logging

    bot = make_notice_bot((7, 8))
    original = fake_identity_gate.resolver

    async def failing_resolver(channel: str, external_id: str):
        if external_id == "7":
            raise RuntimeError("database is locked")
        return await original(channel, external_id)

    fake_identity_gate.resolver = failing_resolver
    app = _fake_app([_upd(1, 100, user_id=7), _upd(2, 200, user_id=8)])

    with caplog.at_level(logging.ERROR):
        await bot._announce_back_online(app)  # no debe levantar

    assert _warned(app) == [200]
    assert any("aviso de vuelta online" in r.getMessage() for r in caplog.records)
