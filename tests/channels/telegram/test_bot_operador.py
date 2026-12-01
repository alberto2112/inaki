"""``TurnRunner`` traduce la ``Admision`` de la compuerta al ``es_operador`` y la identidad de ``execute()``.

``es_operador`` = privado ∧ vinculado ∧ rol operador (lo decide ``CompuertaTelegram``, no una
lista de la config). Un invitado, un grupo —aunque quien habla sea un operador vinculado— y el
flush de grupo → False. La tabla de la compuerta vive en ``test_compuerta.py``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from inaki.channels.telegram.bot import TelegramBot
from inaki.shared.identity import IdentityScope
from tests.channels.telegram.conftest import ALBERTO, ANA


def _update(user_id: int, chat_type: str) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.type = chat_type
    update.effective_chat.id = user_id if chat_type == "private" else -100
    update.effective_chat.send_message = AsyncMock()
    update.message.chat.type = chat_type
    update.message.text = "hola"
    update.message.reply_text = AsyncMock()
    update.message.set_reaction = AsyncMock()
    return update


async def _mensaje(bot: TelegramBot, update: MagicMock) -> None:
    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="hola"):
        await bot._handle_message(update, MagicMock())


async def test_privado_de_operador_vinculado_es_operador(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.registrar("telegram", "123", ALBERTO)
    bot, ports = make_bot()

    await _mensaje(bot, _update(123, "private"))

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs["es_operador"] is True
    assert kwargs["identidad"] == IdentityScope("user", "alberto")


async def test_privado_de_invitado_vinculado_no_es_operador(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.registrar("telegram", "123", ANA)
    bot, ports = make_bot()

    await _mensaje(bot, _update(123, "private"))

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs["es_operador"] is False
    assert kwargs["identidad"] == IdentityScope("user", "ana")


async def test_privado_no_vinculado_no_corre_turno(make_bot) -> None:
    bot, ports = make_bot()

    await _mensaje(bot, _update(456, "private"))

    ports.run_agent.execute.assert_not_awaited()


async def test_grupo_nunca_es_operador_aunque_el_usuario_sea_operador(
    make_bot, fake_identity_gate
) -> None:
    fake_identity_gate.registrar("telegram", "123", ALBERTO)
    bot, ports = make_bot()
    admision = await bot._compuerta.admitir(_update(123, "supergroup"))

    assert admision is not None
    assert admision.es_operador is False
    assert admision.identidad == IdentityScope("telegram", "-100")
    await bot._turns.run(_update(123, "supergroup"), "hola", admision, chat_type="supergroup")
    assert ports.run_agent.execute.await_args.kwargs["es_operador"] is False


async def test_flush_de_grupo_no_pasa_es_operador(make_bot) -> None:
    """``run_group`` no tiene usuario (es el agente quien habla): jamás es operador."""
    bot, ports = make_bot()
    await bot._turns.run_group("-100", "supergroup", {})

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs.get("es_operador", False) is False
