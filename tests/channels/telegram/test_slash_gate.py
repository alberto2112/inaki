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

NO_VINCULADO, INVITADO, OPERADOR = 1, 2, 3
_CHAT_GRUPO = -100

# comando -> (args, roles que actúan en privado, roles que actúan en grupo)
_TABLA = {
    "cmd_help": ([], {INVITADO, OPERADOR}, {INVITADO, OPERADOR}),
    "cmd_chatid": ([], {INVITADO, OPERADOR}, {INVITADO, OPERADOR}),
    "cmd_stop": ([], {INVITADO, OPERADOR}, {OPERADOR}),
    "cmd_clear": ([], {INVITADO, OPERADOR}, {OPERADOR}),
    "cmd_new": ([], {INVITADO, OPERADOR}, {OPERADOR}),
    "cmd_consolidate": ([], {OPERADOR}, {OPERADOR}),
    "cmd_reconcile": ([], {OPERADOR}, {OPERADOR}),
    "cmd_reload": ([], {OPERADOR}, {OPERADOR}),
    "cmd_scheduler": (["list"], {OPERADOR}, {OPERADOR}),
    "cmd_ratelimit": ([], {OPERADOR}, {OPERADOR}),
    "cmd_model": ([], {OPERADOR}, {OPERADOR}),
    "cmd_effort": ([], {OPERADOR}, {OPERADOR}),
    "cmd_temperature": ([], {OPERADOR}, {OPERADOR}),
}


def _update(user_id: int, *, grupo: bool, chat_id: int | None = None) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = (
        chat_id if chat_id is not None else (_CHAT_GRUPO if grupo else user_id)
    )
    update.effective_chat.type = "supergroup" if grupo else "private"
    update.message.reply_text = AsyncMock()
    return update


def _context(*args: str) -> MagicMock:
    context = MagicMock()
    context.args = list(args)
    return context


@pytest.fixture
def bot(make_bot, fake_identity_gate):
    fake_identity_gate.registrar("telegram", str(INVITADO), ANA)
    fake_identity_gate.registrar("telegram", str(OPERADOR), ALBERTO)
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


def _casos() -> list[tuple[str, int, bool, bool]]:
    casos = []
    for comando, (_args, privado, grupo) in _TABLA.items():
        for rol in (NO_VINCULADO, INVITADO, OPERADOR):
            casos.append((comando, rol, False, rol in privado))
            casos.append((comando, rol, True, rol in grupo))
    return casos


@pytest.mark.parametrize(("comando", "rol", "en_grupo", "debe_actuar"), _casos())
async def test_tabla_completa(bot, comando, rol, en_grupo, debe_actuar) -> None:
    args = _TABLA[comando][0]
    update = _update(rol, grupo=en_grupo)

    await getattr(bot._commands, comando)(update, _context(*args))

    assert (update.message.reply_text.await_count > 0) is debe_actuar


async def test_chatid_en_grupo_salta_allowed_chat_ids(bot) -> None:
    update = _update(INVITADO, grupo=True, chat_id=-999)  # -999 no está en allowed_chat_ids

    await bot._commands.cmd_chatid(update, _context())

    update.message.reply_text.assert_awaited_once_with("-999")


async def test_el_resto_en_grupo_respeta_allowed_chat_ids(bot) -> None:
    update = _update(OPERADOR, grupo=True, chat_id=-999)

    await bot._commands.cmd_clear(update, _context())

    update.message.reply_text.assert_not_awaited()
    bot.ports.history.clear_history.assert_not_awaited()


@pytest.mark.parametrize("comando", ["cmd_model", "cmd_effort", "cmd_temperature"])
async def test_set_modelo_solo_operador_privado(bot, comando) -> None:
    valor = "1" if comando == "cmd_temperature" else "x"
    tools = bot.ports.tools

    # Operador en privado: aplica el set.
    await getattr(bot._commands, comando)(_update(OPERADOR, grupo=False), _context(valor))
    sets = [c for c in tools.execute.await_args_list if c.kwargs.get("operation") == "set"]
    assert len(sets) == 1

    # Operador en grupo: se le dice que es solo por privado, sin tocar la tool.
    tools.execute.reset_mock()
    grupo = _update(OPERADOR, grupo=True)
    await getattr(bot._commands, comando)(grupo, _context(valor))
    tools.execute.assert_not_awaited()
    assert "por privado" in grupo.message.reply_text.await_args.args[0]

    # Invitado y no vinculado: silencio, sin tocar la tool.
    for rol in (INVITADO, NO_VINCULADO):
        update = _update(rol, grupo=False)
        await getattr(bot._commands, comando)(update, _context(valor))
        update.message.reply_text.assert_not_awaited()
    tools.execute.assert_not_awaited()


async def test_revocado_silencio(bot, fake_identity_gate) -> None:
    fake_identity_gate._puertas.pop(("telegram", str(OPERADOR)))  # revocado: el gate ya no lo ve

    for comando, (args, _p, _g) in _TABLA.items():
        update = _update(OPERADOR, grupo=False)
        await getattr(bot._commands, comando)(update, _context(*args))
        assert update.message.reply_text.await_count == 0, comando


async def test_el_rol_sale_del_remitente_exacto(bot, fake_identity_gate) -> None:
    """Un operador en el chat no eleva a otro: se resuelve el ``user.id`` de cada update."""
    update = _update(INVITADO, grupo=True)

    await bot._commands.cmd_consolidate(update, _context())

    update.message.reply_text.assert_not_awaited()
    assert ("telegram", str(INVITADO)) in fake_identity_gate.consultas


async def test_vinculado_sin_este_agente_silencio(bot, fake_identity_gate) -> None:
    """Un vinculado restringido a OTROS agentes no usa los slash de este bot: el mismo
    criterio que la compuerta del turno (``UsuarioResuelto.permite``)."""
    restringido = ALBERTO.model_copy(update={"agentes": ("otro-agente",)})
    fake_identity_gate.registrar("telegram", str(OPERADOR), restringido)

    for comando, (args, _p, _g) in _TABLA.items():
        for en_grupo in (False, True):
            update = _update(OPERADOR, grupo=en_grupo)
            await getattr(bot._commands, comando)(update, _context(*args))
            assert update.message.reply_text.await_count == 0, (comando, en_grupo)
