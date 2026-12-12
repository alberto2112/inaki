"""``TurnRunner`` traduce la ``Admission`` de la compuerta al ``is_operator`` y la identidad de ``execute()``.

``is_operator`` = privado ∧ vinculado ∧ rol operador (lo decide ``TelegramGate``, no una
lista de la config). Un invitado, un grupo —aunque quien habla sea un operador vinculado— y el
flush de grupo → False. La tabla de la compuerta vive en ``test_gate.py``.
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


async def _message(bot: TelegramBot, update: MagicMock) -> None:
    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="hola"):
        await bot._handle_message(update, MagicMock())


async def test_private_of_linked_operator_is_operator(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.register("telegram", "123", ALBERTO)
    bot, ports = make_bot()

    await _message(bot, _update(123, "private"))

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs["is_operator"] is True
    assert kwargs["identity"] == IdentityScope("user", "alberto")


async def test_private_of_linked_guest_is_not_operator(make_bot, fake_identity_gate) -> None:
    fake_identity_gate.register("telegram", "123", ANA)
    bot, ports = make_bot()

    await _message(bot, _update(123, "private"))

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs["is_operator"] is False
    assert kwargs["identity"] == IdentityScope("user", "ana")


async def test_unlinked_private_does_not_run_turn(make_bot) -> None:
    bot, ports = make_bot()

    await _message(bot, _update(456, "private"))

    ports.run_agent.execute.assert_not_awaited()


async def test_group_is_never_operator_even_if_user_is_operator(
    make_bot, fake_identity_gate
) -> None:
    fake_identity_gate.register("telegram", "123", ALBERTO)
    bot, ports = make_bot()
    admission = await bot._gate.admit(_update(123, "supergroup"))

    assert admission is not None
    assert admission.is_operator is False
    assert admission.identity == IdentityScope("telegram", "-100")
    await bot._turns.run(_update(123, "supergroup"), "hola", admission, chat_type="supergroup")
    assert ports.run_agent.execute.await_args.kwargs["is_operator"] is False


async def test_group_flush_does_not_pass_is_operator(make_bot) -> None:
    """``run_group`` no tiene usuario (es el agente quien habla): jamás es operador."""
    bot, ports = make_bot()
    await bot._turns.run_group("-100", "supergroup", {})

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs.get("is_operator", False) is False
