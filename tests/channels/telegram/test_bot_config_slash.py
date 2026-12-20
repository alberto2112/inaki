"""``/model``, ``/effort`` y ``/temperature``: atajos de la tool ``config`` desde Telegram.

Sin argumentos leen (``get``, abierto a quien usa los slash); con argumentos cambian
(``set``, solo el operador por privado). ``/model <provider> <modelo>`` cambia los dos
en un solo ``set``. No reimplementan nada: el veredicto y el
texto son los de la tool, y el ``set`` corre con el ``ChannelContext`` del chat
publicado para que la tool agende el aviso de vuelta tras el reinicio.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.ports import TelegramChannelSettings
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.channel_context import current_channel_context
from tests.channels.telegram.conftest import OpenGate


def _bot(tools, *, operators: tuple[str, ...] = ("12345",)) -> TelegramBot:
    cfg = MagicMock()
    cfg.id = "dev"
    cfg.telegram = TelegramChannelSettings(
        token="dummy-token",
        allowed_chat_ids=("-100",),
        reactions=False,
    )
    ports = MagicMock()
    ports.tools = tools
    ports.identity_gate = OpenGate(operators=operators, unlinked=("999",))
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        return TelegramBot(settings=cfg, ports=ports, reloader=None)


def _update(user_id: int = 12345, chat_type: str = "private", chat_id: int = 12345) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = chat_id
    update.effective_chat.type = chat_type
    update.message.reply_text = AsyncMock()
    return update


def _context(*args: str) -> MagicMock:
    context = MagicMock()
    context.args = list(args)
    return context


@pytest.fixture
def tools() -> MagicMock:
    t = MagicMock()
    t.execute = AsyncMock(
        return_value=ToolResult(tool_name="config", output="salida de la tool", success=True)
    )
    return t


@pytest.mark.parametrize(
    ("command", "path"),
    [
        ("cmd_effort", "llm.reasoning_effort"),
        ("cmd_temperature", "llm.temperature"),
    ],
)
async def test_without_argument_reads_value_with_get(tools, command, path):
    update = _update()

    await getattr(_bot(tools)._commands, command)(update, _context())

    tools.execute.assert_awaited_once_with(
        "config", {"operation": "get", "path": path}, operator=True
    )
    update.message.reply_text.assert_awaited_once_with("salida de la tool")


async def test_model_without_argument_shows_provider_and_model_in_one_message(tools):
    async def _execute(name, args, *, operator):
        return ToolResult(tool_name=name, output=f"{args['path']} = x", success=True)

    tools.execute = AsyncMock(side_effect=_execute)
    update = _update()

    await _bot(tools)._commands.cmd_model(update, _context())

    assert [c.args[1]["path"] for c in tools.execute.await_args_list] == [
        "llm.provider",
        "llm.model",
    ]
    update.message.reply_text.assert_awaited_once_with("llm.provider = x\nllm.model = x")


async def test_read_in_group_is_done_by_operator(tools):
    """Leer es del operador, también en un grupo (no cambia nada)."""
    update = _update(chat_type="group", chat_id=-100)

    await _bot(tools)._commands.cmd_temperature(update, _context())

    tools.execute.assert_awaited_once_with(
        "config", {"operation": "get", "path": "llm.temperature"}, operator=True
    )


async def test_model_with_argument_does_set_with_chat_context(tools):
    seen = []

    async def _execute(name, args, *, operator):
        seen.append(current_channel_context())
        return ToolResult(tool_name=name, output="Accepted: ...", success=True)

    tools.execute = AsyncMock(side_effect=_execute)
    update = _update()

    await _bot(tools)._commands.cmd_model(update, _context("claude-opus-5-5"))

    tools.execute.assert_awaited_once_with(
        "config",
        {"operation": "set", "path": "llm.model", "value": "claude-opus-5-5"},
        operator=True,
    )
    (context,) = seen
    assert context is not None
    assert (context.channel_type, context.context_id) == ("telegram", "12345")
    assert current_channel_context() is None  # se restaura al salir
    update.message.reply_text.assert_awaited_once_with("Accepted: ...")


async def test_model_with_provider_changes_both_in_single_set(tools):
    """Dos ``set`` seguidos validarían (y reiniciarían con) un par provider/modelo
    intermedio que nadie pidió: va un solo ``set`` sobre el bloque ``llm``."""
    update = _update()

    await _bot(tools)._commands.cmd_model(update, _context("anthropic", "claude-opus-5-5"))

    tools.execute.assert_awaited_once_with(
        "config",
        {
            "operation": "set",
            "path": "llm",
            "value": {"provider": "anthropic", "model": "claude-opus-5-5"},
        },
        operator=True,
    )
    update.message.reply_text.assert_awaited_once_with("salida de la tool")


@pytest.mark.parametrize(
    ("arg", "value"),
    [("medium", "medium"), ("HIGH", "high"), ("off", None), ("none", None), ("null", None)],
)
async def test_effort_normalizes_and_off_disables(tools, arg, value):
    await _bot(tools)._commands.cmd_effort(_update(), _context(arg))

    tools.execute.assert_awaited_once_with(
        "config",
        {"operation": "set", "path": "llm.reasoning_effort", "value": value},
        operator=True,
    )


@pytest.mark.parametrize(("arg", "value"), [("0.3", 0.3), ("0,5", 0.5), ("1", 1.0)])
async def test_temperature_parses_float(tools, arg, value):
    await _bot(tools)._commands.cmd_temperature(_update(), _context(arg))

    tools.execute.assert_awaited_once_with(
        "config",
        {"operation": "set", "path": "llm.temperature", "value": value},
        operator=True,
    )


async def test_invalid_temperature_does_not_touch_config(tools):
    update = _update()

    await _bot(tools)._commands.cmd_temperature(update, _context("tibia"))

    tools.execute.assert_not_awaited()
    assert "Valor inválido" in update.message.reply_text.await_args.args[0]


@pytest.mark.parametrize(
    ("command", "args", "usage"),
    [
        ("cmd_model", ("anthropic", "claude", "opus"), "Uso: /model [provider] <modelo>"),
        ("cmd_effort", ("high", "medium"), "Uso: /effort <nivel|off>"),
        ("cmd_temperature", ("0.3", "0.5"), "Uso: /temperature <valor>"),
    ],
)
async def test_too_many_arguments_is_usage_error(tools, command, args, usage):
    update = _update()

    await getattr(_bot(tools)._commands, command)(update, _context(*args))

    tools.execute.assert_not_awaited()
    update.message.reply_text.assert_awaited_once_with(usage)


async def test_set_in_group_is_rejected(tools):
    update = _update(chat_type="supergroup", chat_id=-100)

    await _bot(tools)._commands.cmd_model(update, _context("otro-modelo"))

    tools.execute.assert_not_awaited()
    assert "solo por privado" in update.message.reply_text.await_args.args[0]


async def test_set_from_linked_guest_is_silence(tools):
    """777 está vinculado (invitado) pero no es operador: silencio, sin tocar la tool."""
    update = _update(user_id=777, chat_id=777)

    await _bot(tools, operators=("12345",))._commands.cmd_model(update, _context("otro"))

    tools.execute.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()


async def test_unlisted_user_does_nothing(tools):
    update = _update(user_id=999, chat_id=999)

    await _bot(tools)._commands.cmd_model(update, _context())

    tools.execute.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()


async def test_without_tools_warns_unavailable():
    update = _update()

    await _bot(None)._commands.cmd_model(update, _context())

    assert "no está disponible" in update.message.reply_text.await_args.args[0]


async def test_menu_and_help_without_clear_all_and_with_new_ones(tools):
    bot = _bot(tools)
    bot._app.bot.set_my_commands = AsyncMock()
    await bot._commands.setup_commands()
    names = {c.command for c in bot._app.bot.set_my_commands.await_args.args[0]}
    assert "clear_all" not in names
    assert {"model", "effort", "temperature"} <= names

    update = _update()
    await bot._commands.cmd_help(update, _context())
    text = update.message.reply_text.await_args.args[0]
    assert "/clear_all" not in text
    for command in ("/model", "/effort", "/temperature"):
        assert command in text

    handlers = {
        c.args[0].commands
        for c in bot._app.add_handler.call_args_list
        if hasattr(c.args[0], "commands")
    }
    registered = set().union(*handlers)
    assert "clear_all" not in registered
    assert {"model", "effort", "temperature"} <= registered
