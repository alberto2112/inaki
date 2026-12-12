"""Tests para el comando `chat` en inaki/cli.py.

Cubre tareas 9.1, 9.2:
  9.1 — `chat` command con daemon mock; NO instancia AppContainer;
        DaemonClient recibe agent_id correcto.
  9.2 — daemon inalcanzable al startup → mensaje accionable y salida no-zero.

Spec cli-chat-client/spec.md:
  - UUID generated per process
  - Daemon unreachable at startup
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from inaki.config.home import set_inaki_home


@pytest.fixture(autouse=True)
def _home_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Aísla el home de la instancia: cada comando ``inaki`` corre ``ensure_user_config``,
    que aplica las migraciones sobre el home. Sin esto la suite reescribía el
    ``~/.inaki`` real del desarrollador. Se quita ``INAKI_HOME`` porque el callback
    raíz del CLI lo lee y pisaría el override."""
    monkeypatch.delenv("INAKI_HOME", raising=False)
    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_client(health_ok: bool = True) -> MagicMock:
    """Construye un DaemonClient mock con health controlable."""
    client = MagicMock()
    client.health.return_value = health_ok
    from inaki.kernel.domain.chat_turn_result import ChatTurnResult

    client.chat_turn.return_value = ChatTurnResult(reply="resp")
    return client


# ---------------------------------------------------------------------------
# 9.1 — chat command NO instancia AppContainer (tarea 9.1)
# ---------------------------------------------------------------------------


def test_chat_command_no_instance_app_container() -> None:
    """El path `chat` NO debe ensamblar el proceso (habla con el daemon por HTTP)."""
    from inaki.cli import app

    runner = CliRunner()

    mock_client = _make_mock_client(health_ok=True)

    with patch(
        "inaki.cli._common.build_daemon_client",
        return_value=(mock_client, MagicMock(app=MagicMock(default_agent="dev"))),
    ):
        with patch("inaki.channels.cli.runner.run_cli"):
            with patch("inaki.app.assembly.assemble") as mock_assemble:
                runner.invoke(app, ["chat", "--agent", "dev"])
                assert not mock_assemble.called, (
                    "el proceso se ensambló en el path chat — violación del diseño"
                )


def test_chat_command_passes_agent_id_runner() -> None:
    """El comando `chat --agent dev` pasa 'dev' al runner."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_client(health_ok=True)
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "default"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        with patch("inaki.channels.cli.runner.run_cli") as mock_run_cli:
            runner.invoke(app, ["chat", "--agent", "dev"])

    mock_run_cli.assert_called_once()
    args = mock_run_cli.call_args[0]
    # args: (client, agent_id)
    assert args[1] == "dev"


def test_chat_command_uses_default_agent_if_does_not_pass_flag() -> None:
    """Sin --agent, el comando usa global_config.app.default_agent."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_client(health_ok=True)
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "general"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        with patch("inaki.channels.cli.runner.run_cli") as mock_run_cli:
            runner.invoke(app, ["chat"])

    mock_run_cli.assert_called_once()
    args = mock_run_cli.call_args[0]
    assert args[1] == "general"


def test_chat_command_passes_client_runner() -> None:
    """El comando `chat` pasa el DaemonClient construido al runner."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_client(health_ok=True)
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "dev"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        with patch("inaki.channels.cli.runner.run_cli") as mock_run_cli:
            runner.invoke(app, ["chat", "--agent", "dev"])

    args = mock_run_cli.call_args[0]
    assert args[0] is mock_client


# ---------------------------------------------------------------------------
# 9.2 — daemon inalcanzable al startup (tarea 9.2)
# ---------------------------------------------------------------------------


def test_chat_daemon_unreachable_exits_no_zero() -> None:
    """Daemon inalcanzable → salida con código no-zero."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_client(health_ok=False)
    mock_global_config = MagicMock()

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        with patch("inaki.channels.cli.runner.run_cli") as mock_run_cli:
            result = runner.invoke(app, ["chat"])

    assert result.exit_code != 0
    # run_cli no debe haber sido llamado
    mock_run_cli.assert_not_called()


def test_chat_daemon_unreachable_prints_message_actionable() -> None:
    """Daemon inalcanzable → imprime mensaje con instrucción para `inaki daemon`."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_client(health_ok=False)
    mock_global_config = MagicMock()

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        result = runner.invoke(app, ["chat"])

    output = result.output + (result.stdout if hasattr(result, "stdout") else "")
    assert "daemon" in output.lower() or "inaki daemon" in output.lower()


# ---------------------------------------------------------------------------
# --task con scope opcional (--channel + --chat-id)
# ---------------------------------------------------------------------------


def _make_mock_task_client() -> MagicMock:
    """Mock de DaemonClient para flujo --task: health OK + task_turn devuelve ChatTurnResult."""
    from inaki.kernel.domain.chat_turn_result import ChatTurnResult

    client = MagicMock()
    client.health.return_value = True
    client.task_turn.return_value = ChatTurnResult(reply="resultado")
    return client


def test_task_without_scope_invokes_task_turn_without_channel_chat_id() -> None:
    """`inaki --task "x"` invoca task_turn(agent_id, "x") sin channel/chat_id."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_task_client()
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "dev"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        result = runner.invoke(app, ["--task", "hola"])

    assert result.exit_code == 0
    mock_client.task_turn.assert_called_once()
    args, kwargs = mock_client.task_turn.call_args
    # Acepta firma posicional o por kwargs
    all_items = {**dict(zip(("agent_id", "mensaje"), args)), **kwargs}
    assert all_items["agent_id"] == "dev"
    assert all_items["mensaje"] == "hola"
    assert all_items.get("channel") is None
    assert all_items.get("chat_id") is None


def test_task_with_channel_and_chat_id_invokes_task_turn_with_scope() -> None:
    """`inaki --task "x" --channel=telegram --chat-id=-1001...` propaga scope a task_turn."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_task_client()
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "anacleto"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        result = runner.invoke(
            app,
            [
                "--task",
                "saludo del miércoles",
                "--channel=telegram",
                "--chat-id=-1001582404077",
            ],
        )

    assert result.exit_code == 0
    args, kwargs = mock_client.task_turn.call_args
    all_items = {**dict(zip(("agent_id", "mensaje"), args)), **kwargs}
    assert all_items["channel"] == "telegram"
    assert all_items["chat_id"] == "-1001582404077"


def test_task_chat_id_negative_with_shape_anyway_not_interpreted_as_flag() -> None:
    """El chat_id negativo (Telegram grupos) NO debe ser interpretado como flag por Click cuando se usa la forma `--chat-id=-1001...`."""
    from inaki.cli import app

    runner = CliRunner()
    mock_client = _make_mock_task_client()
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "dev"

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        result = runner.invoke(
            app,
            ["--task", "x", "--channel=telegram", "--chat-id=-1001582404077"],
        )

    # No exit code de error de parsing (Click tira 2 cuando confunde con flag desconocida)
    assert result.exit_code == 0, f"Click confundió el chat_id negativo: {result.output}"
