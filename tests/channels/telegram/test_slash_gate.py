"""Regla de los slash commands (#5230): quién puede cada comando, por ``user.id`` exacto.

- Vinculado (cualquier rol): ``/help``, ``/chatid`` (cualquier chat, salta ``allowed_chat_ids``)
  y ``/stop`` ``/clear`` ``/new`` en su privado.
- Operador: ``/consolidate`` ``/reconcile`` ``/reload`` ``/scheduler`` ``/ratelimit``, la lectura
  de ``/model`` ``/effort`` ``/temperature`` y ``/stop`` ``/clear`` ``/new`` en un grupo.
- Operador en privado: el ``set`` de ``/model`` ``/effort`` ``/temperature``.
- No vinculado (o revocado): silencio.

El veredicto sale de ``IIdentityGate.resolver`` con el remitente exacto, no de los turnos.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.ports.tool_port import ToolResult
from tests.channels.telegram.conftest import ALBERTO, ANA

UNLINKED, GUEST, OPERATOR = 1, 2, 3
_GROUP_CHAT = -100

# comando -> (args, roles que actúan en privado, roles que actúan en grupo)
_TABLE = {
    "cmd_help": ([], {GUEST, OPERATOR}, {GUEST, OPERATOR}),
    "cmd_chatid": ([], {GUEST, OPERATOR}, {GUEST, OPERATOR}),
    "cmd_stop": ([], {GUEST, OPERATOR}, {OPERATOR}),
    "cmd_clear": ([], {GUEST, OPERATOR}, {OPERATOR}),
    "cmd_new": ([], {GUEST, OPERATOR}, {OPERATOR}),
    "cmd_consolidate": ([], {OPERATOR}, {OPERATOR}),
    "cmd_reconcile": ([], {OPERATOR}, {OPERATOR}),
    "cmd_reload": ([], {OPERATOR}, {OPERATOR}),
    "cmd_scheduler": (["list"], {OPERATOR}, {OPERATOR}),
    "cmd_ratelimit": ([], {OPERATOR}, {OPERATOR}),
    "cmd_model": ([], {OPERATOR}, {OPERATOR}),
    "cmd_effort": ([], {OPERATOR}, {OPERATOR}),
    "cmd_temperature": ([], {OPERATOR}, {OPERATOR}),
}


def _update(user_id: int, *, group: bool, chat_id: int | None = None) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = (
        chat_id if chat_id is not None else (_GROUP_CHAT if group else user_id)
    )
    update.effective_chat.type = "supergroup" if group else "private"
    update.message.reply_text = AsyncMock()
    return update


def _context(*args: str) -> MagicMock:
    context = MagicMock()
    context.args = list(args)
    return context


@pytest.fixture
def bot(make_bot, fake_identity_gate):
    fake_identity_gate.register("telegram", str(GUEST), ANA)
    fake_identity_gate.register("telegram", str(OPERATOR), ALBERTO)
    bot, ports = make_bot()
    ports.consolidate_memory.execute = AsyncMock(return_value="ok")
    ports.reconcile_memory.execute = AsyncMock(return_value="ok")
    ports.schedule_task.list_tasks = AsyncMock(return_value=[])
    ports.scope_registry.request_cancel = AsyncMock(return_value=True)
    ports.history.clear_history = AsyncMock(return_value=None)
    ports.tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="config", output="salida", success=True)
    )
    bot._commands._reloader = MagicMock()
    bot._commands._reloader.request_reload.return_value = []
    bot.ports = ports
    return bot


def _cases() -> list[tuple[str, int, bool, bool]]:
    cases = []
    for command, (_args, private, group) in _TABLE.items():
        for role in (UNLINKED, GUEST, OPERATOR):
            cases.append((command, role, False, role in private))
            cases.append((command, role, True, role in group))
    return cases


@pytest.mark.parametrize(("command", "role", "in_group", "should_act"), _cases())
async def test_full_table(bot, command, role, in_group, should_act) -> None:
    args = _TABLE[command][0]
    update = _update(role, group=in_group)

    await getattr(bot._commands, command)(update, _context(*args))

    assert (update.message.reply_text.await_count > 0) is should_act


async def test_chatid_in_group_skips_allowed_chat_ids(bot) -> None:
    update = _update(GUEST, group=True, chat_id=-999)  # -999 no está en allowed_chat_ids

    await bot._commands.cmd_chatid(update, _context())

    update.message.reply_text.assert_awaited_once_with("-999")


async def test_rest_in_group_respects_allowed_chat_ids(bot) -> None:
    update = _update(OPERATOR, group=True, chat_id=-999)

    await bot._commands.cmd_clear(update, _context())

    update.message.reply_text.assert_not_awaited()
    bot.ports.history.clear_history.assert_not_awaited()


@pytest.mark.parametrize("command", ["cmd_model", "cmd_effort", "cmd_temperature"])
async def test_set_model_only_private_operator(bot, command) -> None:
    value = "1" if command == "cmd_temperature" else "x"
    tools = bot.ports.tools

    # Operador en privado: aplica el set.
    await getattr(bot._commands, command)(_update(OPERATOR, group=False), _context(value))
    sets = [c for c in tools.execute.await_args_list if c.args[1].get("operation") == "set"]
    assert len(sets) == 1
    assert sets[0].kwargs == {"operator": True}

    # Operador en grupo: se le dice que es solo por privado, sin tocar la tool.
    tools.execute.reset_mock()
    group = _update(OPERATOR, group=True)
    await getattr(bot._commands, command)(group, _context(value))
    tools.execute.assert_not_awaited()
    assert "por privado" in group.message.reply_text.await_args.args[0]

    # Invitado y no vinculado: silencio, sin tocar la tool.
    for role in (GUEST, UNLINKED):
        update = _update(role, group=False)
        await getattr(bot._commands, command)(update, _context(value))
        update.message.reply_text.assert_not_awaited()
    tools.execute.assert_not_awaited()


async def test_revoked_silence(bot, fake_identity_gate) -> None:
    fake_identity_gate._gates.pop(("telegram", str(OPERATOR)))  # revocado: el gate ya no lo ve

    for command, (args, _p, _g) in _TABLE.items():
        update = _update(OPERATOR, group=False)
        await getattr(bot._commands, command)(update, _context(*args))
        assert update.message.reply_text.await_count == 0, command


async def test_role_comes_from_exact_sender(bot, fake_identity_gate) -> None:
    """Un operador en el chat no eleva a otro: se resuelve el ``user.id`` de cada update."""
    update = _update(GUEST, group=True)

    await bot._commands.cmd_consolidate(update, _context())

    update.message.reply_text.assert_not_awaited()
    assert ("telegram", str(GUEST)) in fake_identity_gate.queries


async def test_linked_without_this_agent_silence(bot, fake_identity_gate) -> None:
    """Un vinculado restringido a OTROS agentes no usa los slash de este bot: el mismo
    criterio que la compuerta del turno (``ResolvedUser.permite``)."""
    restricted = ALBERTO.model_copy(update={"agents": ("otro-agente",)})
    fake_identity_gate.register("telegram", str(OPERATOR), restricted)

    for command, (args, _p, _g) in _TABLE.items():
        for in_group in (False, True):
            update = _update(OPERATOR, group=in_group)
            await getattr(bot._commands, command)(update, _context(*args))
            assert update.message.reply_text.await_count == 0, (command, in_group)
