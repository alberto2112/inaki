"""Fixtures del canal Telegram: un ``TelegramBot`` real armado con un ``IIdentityGate`` falso."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.compuerta import Admision
from inaki.channels.telegram.ports import TelegramChannelSettings
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.shared.identity import IdentityScope
from tests.conftest import FakeIdentityGate

ANA = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO)
ALBERTO = UsuarioResuelto(usuario_id="alberto", nombre="Alberto", rol=Rol.OPERADOR)

ADMISION_PRIVADA = Admision(identidad=IdentityScope("user", "ana"), es_operador=False)
ADMISION_OPERADOR = Admision(identidad=IdentityScope("user", "alberto"), es_operador=True)
ADMISION_GRUPO = Admision(identidad=IdentityScope("telegram", "-100"), es_operador=False)


class GateAbierto(FakeIdentityGate):
    """Todo remitente privado está vinculado (invitado, u operador si está en ``operadores``).

    ``desvincular`` lo deja sin vínculo. Para los tests de handlers que no ejercen la compuerta
    pero necesitan un remitente admitido."""

    def __init__(self, *, operadores: tuple[str, ...] = (), desvinculados: tuple[str, ...] = ()):
        super().__init__()
        self.operadores = set(operadores)
        self.desvinculados = set(desvinculados)

    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        self.consultas.append((canal, id_externo))
        if id_externo in self.desvinculados:
            return None
        return ALBERTO if id_externo in self.operadores else ANA


@pytest.fixture
def make_bot(fake_identity_gate) -> Callable[..., tuple[TelegramBot, MagicMock]]:
    """``make_bot(**settings)`` → ``(bot, ports)``; el gate es ``fake_identity_gate``.

    ``ports`` es un ``MagicMock`` con ``run_agent.execute``, ``history`` y el scope registry
    ya preparados; el ``Application`` de PTB está parchado."""

    def _make(**telegram: object) -> tuple[TelegramBot, MagicMock]:
        settings = MagicMock()
        settings.id = "inaki"
        settings.name = "Inaki"
        settings.description = "Asistente"
        settings.telegram = TelegramChannelSettings(
            token="fake-token",
            allowed_chat_ids=("-100",),
            **telegram,  # type: ignore[arg-type]
        )
        ports = MagicMock()
        ports.identity_gate = fake_identity_gate
        ports.run_agent.execute = AsyncMock(return_value="ok")
        ports.run_agent.set_extra_system_sections = MagicMock()
        ports.run_agent.get_agent_info.return_value.id = "inaki"
        ports.history.record_user_message = AsyncMock(return_value=None)
        ports.scope_registry.try_mark_busy = AsyncMock(return_value=True)
        ports.scope_registry.mark_idle = AsyncMock(return_value=None)
        with patch("inaki.channels.telegram.bot.Application"):
            bot = TelegramBot(settings, ports)
        return bot, ports

    return _make
