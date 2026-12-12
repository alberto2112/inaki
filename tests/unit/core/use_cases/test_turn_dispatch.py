"""Tests de ``dispatch_inbound_turn`` — la política in-flight-message-injection
centralizada que comparten los adapters inbound (Telegram, REST, admin REST).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.turn_dispatch import INFLIGHT_ACK, dispatch_inbound_turn

SCOPE = ("dev", "telegram", "123")


@pytest.fixture
def scope_registry() -> MagicMock:
    registry = MagicMock()
    registry.try_mark_busy = AsyncMock(return_value=True)
    registry.mark_idle = AsyncMock(return_value=None)
    return registry


@pytest.fixture
def history() -> MagicMock:
    agent = MagicMock()
    agent.record_user_message = AsyncMock(return_value=None)
    return agent


class TestScopeFree:
    async def test_executes_turn_and_returns_response(self, scope_registry, history) -> None:
        execute = AsyncMock(return_value="respuesta del agente")

        result = await dispatch_inbound_turn(
            scope_registry=scope_registry,
            history=history,
            scope=SCOPE,
            message="hola",
            execute=execute,
        )

        assert result.executed is True
        assert result.reply == "respuesta del agente"
        execute.assert_awaited_once()
        history.record_user_message.assert_not_called()

    async def test_releases_slot_after_executing(self, scope_registry, history) -> None:
        await dispatch_inbound_turn(
            scope_registry=scope_registry,
            history=history,
            scope=SCOPE,
            message="hola",
            execute=AsyncMock(return_value="ok"),
        )

        scope_registry.try_mark_busy.assert_awaited_once_with(SCOPE)
        scope_registry.mark_idle.assert_awaited_once_with(SCOPE)

    async def test_releases_slot_even_if_execute_raises(self, scope_registry, history) -> None:
        """Garantía clave: un turno que explota NO deja el scope busy para siempre."""
        execute = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            await dispatch_inbound_turn(
                scope_registry=scope_registry,
                history=history,
                scope=SCOPE,
                message="hola",
                execute=execute,
            )

        scope_registry.mark_idle.assert_awaited_once_with(SCOPE)


class TestScopeBusy:
    async def test_persists_message_with_correct_scope(self, scope_registry, history) -> None:
        """El channel y chat_id del record salen de la tupla scope — el loop
        activo drena history filtrando por ese mismo scope."""
        scope_registry.try_mark_busy = AsyncMock(return_value=False)

        result = await dispatch_inbound_turn(
            scope_registry=scope_registry,
            history=history,
            scope=SCOPE,
            message="dato nuevo",
            execute=AsyncMock(),
        )

        assert result.executed is False
        assert result.reply == INFLIGHT_ACK
        history.record_user_message.assert_awaited_once_with("dato nuevo", "telegram", "123")

    async def test_does_not_execute_or_release_foreign_slot(self, scope_registry, history) -> None:
        """No adquirimos el slot → no lo liberamos: lo tiene el turno en curso,
        que lo soltará en su propio finally."""
        scope_registry.try_mark_busy = AsyncMock(return_value=False)
        execute = AsyncMock()

        await dispatch_inbound_turn(
            scope_registry=scope_registry,
            history=history,
            scope=SCOPE,
            message="dato nuevo",
            execute=execute,
        )

        execute.assert_not_called()
        scope_registry.mark_idle.assert_not_called()
