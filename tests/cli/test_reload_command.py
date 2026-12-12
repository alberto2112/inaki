"""``inaki reload`` avisa qué cambios de runtime descarta el reload (config-set-efimero)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner


def _invoke(response: dict) -> tuple:
    from inaki.cli import app

    client = MagicMock()
    client.health.return_value = True
    client.daemon_reload.return_value = response
    with (
        patch("inaki.cli._common.build_daemon_client", return_value=(client, MagicMock())),
        patch("inaki.cli._common.resolve_dirs", return_value=(Path("/x"), Path("/y"))),
    ):
        result = CliRunner().invoke(app, ["reload"])
    return result, client


def test_reload_prints_discarded_changes_before_restarting():
    result, client = _invoke(
        {
            "reloading": True,
            "overrides_descartados": ["anacleto: llm.model = 'x'", "global: user.timezone = 'UTC'"],
        }
    )

    assert result.exit_code == 0
    client.daemon_reload.assert_called_once_with()
    lines = result.output.splitlines()
    assert "Se descartan 2 cambio(s) de runtime:" in lines[0]
    assert any("anacleto: llm.model = 'x'" in line for line in lines)
    assert any("global: user.timezone = 'UTC'" in line for line in lines)
    assert lines[-1] == "Daemon reiniciando..."


def test_reload_without_discarded_does_not_print_warning():
    result, _ = _invoke({"reloading": True, "overrides_descartados": []})

    assert result.exit_code == 0
    assert result.output.strip() == "Daemon reiniciando..."


def test_reload_against_old_daemon_without_the_field():
    """Un daemon anterior a esta feature no devuelve ``overrides_descartados``."""
    result, _ = _invoke({"reloading": True})

    assert result.exit_code == 0
    assert result.output.strip() == "Daemon reiniciando..."
