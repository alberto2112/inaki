"""``inaki service install|uninstall``: render puro, camino sin root y camino con root."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from inaki.cli import service
from inaki.cli.service import render_unit, service_app
from inaki.config.boundary import EXIT_CONFIG
from inaki.config.home import set_inaki_home


@pytest.fixture
def home(tmp_path: Path):
    set_inaki_home(tmp_path / "inaki-home")
    yield tmp_path / "inaki-home"
    set_inaki_home(None)


@pytest.fixture
def env(home: Path):
    """Usuario, grupo y ejecutable fijos: lo que varía por máquina no entra al test."""
    with (
        patch.object(service, "_user_and_group", return_value=("pi", "pi")),
        patch.object(service, "cli_path", return_value=Path("/opt/venv/bin/inaki")),
    ):
        yield


def test_render_unit_points_to_absolute_executable_and_home() -> None:
    unit = render_unit(
        user="pi", group="pi", exec_start=Path("/opt/venv/bin/inaki"), home=Path("/srv/inaki")
    )
    assert "ExecStart=/opt/venv/bin/inaki daemon\n" in unit
    assert "Environment=INAKI_HOME=/srv/inaki\n" in unit
    assert "WorkingDirectory=/srv/inaki\n" in unit
    assert "User=pi\nGroup=pi\n" in unit
    assert "WantedBy=multi-user.target" in unit


def test_config_error_does_not_restart_but_crash_does() -> None:
    """Sin esto, una config rota es un loop infinito de arranques cada 5 s.

    El freno por defecto de systemd (5 arranques en 10 s) nunca salta con
    ``RestartSec=5s``. El borde de config sale con ``EXIT_CONFIG`` y la unidad no
    reinicia ESE código; cualquier otro fallo (un crash) se sigue reiniciando.
    """
    unit = render_unit(
        user="pi", group="pi", exec_start=Path("/opt/venv/bin/inaki"), home=Path("/srv/inaki")
    )
    assert "Restart=on-failure\n" in unit
    assert f"RestartPreventExitStatus={EXIT_CONFIG}\n" in unit


def test_print_shows_unit_without_writing_anything(home: Path, env) -> None:
    result = CliRunner().invoke(service_app, ["install", "--print"])

    assert result.exit_code == 0, result.output
    assert "ExecStart=/opt/venv/bin/inaki daemon" in result.output
    assert not home.exists()


def test_without_root_leaves_unit_in_home_and_dictates_sudo_commands(home: Path, env) -> None:
    with patch.object(service, "_is_root", return_value=False):
        result = CliRunner().invoke(service_app, ["install", "--link-cli"])

    assert result.exit_code == 0, result.output
    draft = home / "inaki.service"
    assert draft.exists()
    assert "ExecStart=/opt/venv/bin/inaki daemon" in draft.read_text()
    assert f"sudo cp {draft} /etc/systemd/system/inaki.service" in result.output
    assert "sudo systemctl enable --now inaki" in result.output
    assert "sudo ln -sfn /opt/venv/bin/inaki /usr/local/bin/inaki" in result.output
    assert "sudo /opt/venv/bin/inaki service install --link-cli" in result.output


def test_under_sudo_default_home_is_real_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Bajo ``sudo``, ``~`` es ``/root``: la unidad salía con ``User=pi`` y
    ``WorkingDirectory=/root/.inaki``, y systemd fallaba en el chdir (``200/CHDIR``)."""
    set_inaki_home(None)
    monkeypatch.delenv("INAKI_HOME", raising=False)
    monkeypatch.setenv("SUDO_USER", "pi")
    with (
        patch.object(service, "_user_and_group", return_value=("pi", "pi")),
        patch.object(service, "cli_path", return_value=Path("/opt/venv/bin/inaki")),
        patch.object(service, "_user_directory", return_value=tmp_path / "pi"),
    ):
        result = CliRunner().invoke(service_app, ["install", "--print"])

    expected = (tmp_path / "pi" / ".inaki").resolve()
    assert result.exit_code == 0, result.output
    assert f"WorkingDirectory={expected}\n" in result.output
    assert f"Environment=INAKI_HOME={expected}\n" in result.output


def test_under_sudo_explicit_home_is_respected(
    home: Path, env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--home`` (o ``INAKI_HOME``) gana: solo se corrige el default, que es el que miente."""
    monkeypatch.setenv("SUDO_USER", "pi")
    with patch.object(service, "_user_directory", return_value=Path("/home/pi")):
        result = CliRunner().invoke(service_app, ["install", "--print"])

    assert result.exit_code == 0, result.output
    assert f"WorkingDirectory={home.resolve()}\n" in result.output


def test_with_root_writes_unit_and_enables_it(home: Path, env, tmp_path: Path) -> None:
    target = tmp_path / "etc" / "inaki.service"
    target.parent.mkdir()
    systemctl = MagicMock()
    with (
        patch.object(service, "_is_root", return_value=True),
        patch.object(service, "UNIT_PATH", target),
        patch.object(service, "_systemctl", systemctl),
    ):
        result = CliRunner().invoke(service_app, ["install"])

    assert result.exit_code == 0, result.output
    assert "ExecStart=/opt/venv/bin/inaki daemon" in target.read_text()
    assert oct(target.stat().st_mode & 0o777) == "0o644"
    assert [c.args for c in systemctl.call_args_list] == [
        ("daemon-reload",),
        ("enable", "inaki"),
        ("restart", "inaki"),
    ]
    assert "Servicio instalado" in result.output


def test_without_link_cli_does_not_touch_usr_local_bin(home: Path, env, tmp_path: Path) -> None:
    link = tmp_path / "usr-local-bin" / "inaki"
    with (
        patch.object(service, "_is_root", return_value=True),
        patch.object(service, "UNIT_PATH", tmp_path / "inaki.service"),
        patch.object(service, "CLI_LINK", link),
        patch.object(service, "_systemctl", MagicMock()),
    ):
        CliRunner().invoke(service_app, ["install"])
        assert not link.exists()
        CliRunner().invoke(service_app, ["install", "--link-cli"])
        assert link.is_symlink() and os.readlink(link) == "/opt/venv/bin/inaki"


def test_uninstall_with_root_disables_and_deletes(home: Path, tmp_path: Path) -> None:
    unit = tmp_path / "inaki.service"
    unit.write_text("x")
    systemctl = MagicMock()
    with (
        patch.object(service, "_is_root", return_value=True),
        patch.object(service, "UNIT_PATH", unit),
        patch.object(service, "CLI_LINK", tmp_path / "no-existe"),
        patch.object(service, "_systemctl", systemctl),
    ):
        result = CliRunner().invoke(service_app, ["uninstall"])

    assert result.exit_code == 0, result.output
    assert not unit.exists()
    assert [c.args for c in systemctl.call_args_list] == [
        ("disable", "--now", "inaki"),
        ("daemon-reload",),
    ]


def test_uninstall_without_root_dictates_commands(home: Path) -> None:
    with patch.object(service, "_is_root", return_value=False):
        result = CliRunner().invoke(service_app, ["uninstall"])

    assert result.exit_code == 0, result.output
    assert "sudo systemctl disable --now inaki" in result.output
