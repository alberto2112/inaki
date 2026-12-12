"""Fixtures del canal Telegram: un ``TelegramBot`` real armado con un ``IIdentityGate`` falso."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.identity_gate import Admission
from inaki.channels.telegram.ports import TelegramChannelSettings
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.shared.identity import IdentityScope
from tests.conftest import FakeIdentityGate

ANA = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST)
ALBERTO = ResolvedUser(user_id="alberto", name="Alberto", role=UserRole.OPERATOR)

ADMISSION_PRIVATE = Admission(identity=IdentityScope("user", "ana"), is_operator=False)
ADMISSION_OPERATOR = Admission(identity=IdentityScope("user", "alberto"), is_operator=True)
ADMISSION_GROUP = Admission(identity=IdentityScope("telegram", "-100"), is_operator=False)


class OpenGate(FakeIdentityGate):
    """Todo remitente privado está vinculado (invitado, u operador si está en ``operadores``).

    ``unlink`` lo deja sin vínculo. Para los tests de handlers que no ejercen la compuerta
    pero necesitan un remitente admitido."""

    def __init__(self, *, operators: tuple[str, ...] = (), unlinked: tuple[str, ...] = ()):
        super().__init__()
        self.operators = set(operators)
        self.unlinked = set(unlinked)

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        self.queries.append((channel, external_id))
        if external_id in self.unlinked:
            return None
        return ALBERTO if external_id in self.operators else ANA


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
