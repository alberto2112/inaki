"""Tests para el REPL sync de run_cli — comportamiento de sesión y client.

Tras el cambio cli-chat-via-rest, run_cli ya no gestiona ChannelContext directamente
(eso lo hace el router REST del daemon). Aquí verificamos que:
  - El runner usa un session_id UUID consistente dentro de una misma sesión.
  - El runner delega correctamente al IDaemonClient.
  - El runner sale limpiamente ante KeyboardInterrupt y EOFError.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest

from inaki.kernel.domain.chat_turn_result import ChatTurnResult


@pytest.fixture
def mock_client():
    """IDaemonClient mockeado."""
    client = MagicMock()
    client.chat_turn.return_value = ChatTurnResult(reply="respuesta")
    client.chat_clear.return_value = None
    client.chat_history.return_value = []
    return client


def test_run_cli_uses_same_session_id_in_all_turns(mock_client) -> None:
    """Todos los turnos de una misma sesión usan el mismo session_id UUID."""
    from inaki.channels.cli.runner import run_cli

    captured_session_ids: list[str] = []

    def capture(agent_id, session_id, message):
        captured_session_ids.append(session_id)
        return ChatTurnResult(reply="resp")

    mock_client.chat_turn.side_effect = capture

    with patch("builtins.input", side_effect=["hola", "mundo", "/exit"]):
        run_cli(mock_client, "default")

    assert len(captured_session_ids) == 2
    # Ambos turnos de la MISMA sesión deben tener el MISMO session_id
    assert captured_session_ids[0] == captured_session_ids[1]
    # Y debe ser un UUID válido
    uuid.UUID(captured_session_ids[0])


def test_run_cli_delegates_messages_client(mock_client) -> None:
    """run_cli llama a client.chat_turn por cada mensaje del usuario."""
    from inaki.channels.cli.runner import run_cli

    with patch("builtins.input", side_effect=["mensaje de prueba", "/exit"]):
        run_cli(mock_client, "default")

    assert mock_client.chat_turn.call_count == 1
    args = mock_client.chat_turn.call_args[0]
    assert args[0] == "default"  # agent_id
    assert args[2] == "mensaje de prueba"  # mensaje


def test_run_cli_exits_cleanly_on_keyboard_interrupt(mock_client) -> None:
    """KeyboardInterrupt no propaga excepción al caller."""
    from inaki.channels.cli.runner import run_cli

    with patch("builtins.input", side_effect=KeyboardInterrupt()):
        run_cli(mock_client, "default")  # No debe lanzar


def test_run_cli_exits_cleanly_on_eof(mock_client) -> None:
    """EOFError (pipe cerrado) no propaga excepción al caller."""
    from inaki.channels.cli.runner import run_cli

    with patch("builtins.input", side_effect=EOFError()):
        run_cli(mock_client, "default")  # No debe lanzar
