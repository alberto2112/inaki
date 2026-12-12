"""``/start <token>`` (enlace profundo) es la MISMA compuerta que el texto plano.

No es un slash del operador: lo atiende ``cmd_start`` → ``redeem_from``, sin
consultar listas de usuarios. Sin argumentos: vinculado → presentación; privado no vinculado →
"No te conozco…"; grupo → silencio.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from tests.channels.telegram.conftest import ALBERTO, ANA

TOKEN = "ABCD-2345"


def _update(*, chat_type: str = "private", user_id: int = 7) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_user.username = "ana"
    update.effective_chat.type = chat_type
    update.effective_chat.id = user_id if chat_type == "private" else -100
    update.effective_chat.send_message = AsyncMock()
    update.message.text = "/start"
    update.message.reply_text = AsyncMock()
    update.message.delete = AsyncMock()
    return update


def _context(*args: str) -> MagicMock:
    context = MagicMock()
    context.args = list(args)
    return context


async def test_start_with_token_redeems(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ALBERTO)
    bot, ports = make_bot()
    update = _update()

    await bot._commands.cmd_start(update, _context(TOKEN))

    assert fake_identity_gate.redemptions == [(TOKEN, "telegram", "7", "@ana", "inaki")]
    update.message.delete.assert_awaited_once()
    update.effective_chat.send_message.assert_awaited_once_with("Hola, Alberto")
    ports.history.record_user_message.assert_not_awaited()


async def test_start_with_invalid_token(make_bot) -> None:
    bot, _ = make_bot()
    update = _update()

    await bot._commands.cmd_start(update, _context("ZZZZ-2345"))

    update.effective_chat.send_message.assert_awaited_once_with("Token inválido o vencido.")


async def test_start_without_args_linked_introduces(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.register("telegram", "7", ANA)
    bot, _ = make_bot()
    update = _update()

    await bot._commands.cmd_start(update, _context())

    update.message.reply_text.assert_awaited_once_with("Hola, soy Inaki. Asistente")


async def test_start_without_args_unlinked_unknown_user(make_bot) -> None:
    bot, _ = make_bot()
    update = _update()

    await bot._commands.cmd_start(update, _context())

    update.effective_chat.send_message.assert_awaited_once_with(
        "No te conozco. Mandame tu token de registro."
    )
    update.message.reply_text.assert_not_awaited()


async def test_start_in_group_silence(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ANA)
    bot, _ = make_bot()
    update = _update(chat_type="supergroup")

    await bot._commands.cmd_start(update, _context())
    await bot._commands.cmd_start(update, _context(TOKEN))

    assert fake_identity_gate.redemptions == []
    update.message.reply_text.assert_not_awaited()
    update.effective_chat.send_message.assert_not_awaited()
    update.message.delete.assert_not_awaited()


async def test_start_is_not_operator_slash(make_bot, fake_identity_gate) -> None:
    """Un usuario sin vínculo previo canjea su token por ``/start``."""
    fake_identity_gate.register_token(TOKEN, ANA)
    bot, _ = make_bot()
    update = _update(user_id=7)

    await bot._commands.cmd_start(update, _context(TOKEN))

    update.effective_chat.send_message.assert_awaited_once_with("Hola, Ana")
