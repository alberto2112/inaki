"""``inaki service install|uninstall`` — la unidad systemd, generada desde el paquete.

Reemplaza a ``systemd/install.sh`` (que vivía en el repo y asumía un venv en
``<repo>/.venv``). La unidad se renderiza con la ruta ABSOLUTA del ``inaki``
que está corriendo este comando, así sirve igual para un venv del repo, para
pipx o para cualquier otro intérprete: el daemon no depende del ``PATH``.

Sin root no se toca nada: el comando escribe la unidad en ``<home>/inaki.service``
y muestra los tres ``sudo`` exactos. Con root (``sudo``) los ejecuta. Ese
diseño evita que ``sudo inaki`` tenga que ENCONTRAR ``inaki`` en el PATH de root,
que con pipx (``~/.local/bin``) no lo está.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import typer

from inaki.cli._common import reject_remote
from inaki.config.boundary import EXIT_CONFIG
from inaki.config.home import get_inaki_home, home_is_default

service_app = typer.Typer(help="Instalar o quitar la unidad systemd del daemon.")


@service_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "service")


UNIT_NAME = "inaki.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
CLI_LINK = Path("/usr/local/bin/inaki")

_TEMPLATE = """\
[Unit]
Description=Inaki — asistente personal agentico
Documentation=https://github.com/alberto2112/inaki
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Group={group}
WorkingDirectory={home}
Environment=INAKI_HOME={home}
ExecStart={exec_start} daemon
ExecReload=/bin/kill -HUP $MAINPID

# Reiniciar automáticamente si falla (salvo salida limpia o señal de stop).
# Un error de config (exit {exit_config}) NO se reinicia: ningún reinicio lo arregla y
# el freno por defecto de systemd no salta con RestartSec=5s, así que era un loop
# infinito. Ver el mensaje con: journalctl -u inaki -n 20
Restart=on-failure
RestartSec=5s
RestartPreventExitStatus={exit_config}

# Logs van a journald (ver con: journalctl -u inaki -f)
StandardOutput=journal
StandardError=journal
SyslogIdentifier=inaki

# Límites de recursos para Raspberry Pi 5 (4GB RAM). Ajustar según uso real.
MemoryMax=2G
TasksMax=64

# Shutdown gracioso: SIGTERM, esperar 30s, luego SIGKILL
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""


def render_unit(*, user: str, group: str, exec_start: Path, home: Path) -> str:
    """La unidad como texto. Función pura: lo único que se testea del render."""
    return _TEMPLATE.format(
        user=user, group=group, exec_start=exec_start, home=home, exit_config=EXIT_CONFIG
    )


def cli_path() -> Path:
    """Ruta absoluta del ``inaki`` que está corriendo: el console script del entorno actual.

    Bajo ``python -m inaki`` ``argv[0]`` no es el script; ahí se cae a ``which``.
    """
    candidate = Path(sys.argv[0])
    if candidate.name == "inaki" and candidate.exists():
        return candidate.resolve()
    found = shutil.which("inaki")
    if found:
        return Path(found).resolve()
    raise typer.BadParameter(
        "No encuentro el ejecutable `inaki` de este entorno. Corré el comando con el "
        "`inaki` instalado (venv o pipx), no con `python -m`."
    )


def _user_and_group() -> tuple[str, str]:
    """El usuario REAL (el que invocó ``sudo``), nunca root."""
    import grp
    import pwd

    user = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    gid = pwd.getpwnam(user).pw_gid
    return user, grp.getgrgid(gid).gr_name


def _user_directory(user: str) -> Path:
    import pwd

    return Path(pwd.getpwnam(user).pw_dir)


def _instance_home(user: str) -> Path:
    """El home que va a la unidad: el de la instancia del usuario REAL, como el ``User=``.

    Bajo ``sudo`` el default ``~/.inaki`` resuelve contra ``/root``: la unidad salía con
    ``User=<operador>`` y ``WorkingDirectory=/root/.inaki``, y systemd fallaba en el chdir
    (``200/CHDIR``). Un home elegido a mano (``--home`` / ``INAKI_HOME``) no se toca.
    """
    if os.environ.get("SUDO_USER") and home_is_default():
        return _user_directory(user) / ".inaki"
    return get_inaki_home()


def _is_root() -> bool:
    return os.geteuid() == 0


def _systemctl(*args: str) -> None:
    subprocess.run(["systemctl", *args], check=True)


@service_app.command("install")
def install(
    link_cli: bool = typer.Option(
        False,
        "--link-cli",
        help="Además enlaza el CLI en /usr/local/bin/inaki. Ojo: eso lo deja visible para "
        "el shell_exec del agente (el PATH mínimo de systemd incluye /usr/local/bin).",
    ),
    print_only: bool = typer.Option(
        False, "--print", help="Solo muestra la unidad renderizada, sin escribir nada."
    ),
) -> None:
    """Genera la unidad systemd y, con sudo, la instala, habilita y arranca."""
    user, group = _user_and_group()
    home = _instance_home(user).expanduser().resolve()
    exec_start = cli_path()
    unit = render_unit(user=user, group=group, exec_start=exec_start, home=home)

    if print_only:
        typer.echo(unit, nl=False)
        return

    if not _is_root():
        draft = home / UNIT_NAME
        home.mkdir(parents=True, exist_ok=True)
        draft.write_text(unit, encoding="utf-8")
        typer.echo(f"Unidad generada en {draft} (usuario {user}, ejecutable {exec_start}).")
        typer.echo("Para instalarla hacen falta permisos de root. Corré:\n")
        typer.echo(f"  sudo cp {draft} {UNIT_PATH}")
        typer.echo("  sudo systemctl daemon-reload")
        typer.echo("  sudo systemctl enable --now inaki")
        if link_cli:
            typer.echo(f"  sudo ln -sfn {exec_start} {CLI_LINK}")
        typer.echo("\nO repetí este comando con sudo y la ruta completa del ejecutable:")
        typer.echo(f"  sudo {exec_start} service install{' --link-cli' if link_cli else ''}")
        return

    UNIT_PATH.write_text(unit, encoding="utf-8")
    UNIT_PATH.chmod(0o644)
    typer.echo(f"Unidad escrita en {UNIT_PATH} (usuario {user}, ejecutable {exec_start}).")
    if link_cli:
        _link_cli(exec_start)
    _systemctl("daemon-reload")
    _systemctl("enable", "inaki")
    _systemctl("restart", "inaki")
    typer.echo(
        "✓ Servicio instalado y arrancado.\n"
        "  systemctl status inaki     → estado\n"
        "  journalctl -u inaki -f     → logs en tiempo real"
    )


def _link_cli(exec_start: Path) -> None:
    if CLI_LINK.exists() and not CLI_LINK.is_symlink():
        typer.echo(f"  ⚠ {CLI_LINK} ya existe y NO es un symlink — se omite para no pisarlo.")
        return
    CLI_LINK.parent.mkdir(parents=True, exist_ok=True)
    if CLI_LINK.is_symlink():
        CLI_LINK.unlink()
    CLI_LINK.symlink_to(exec_start)
    typer.echo(f"  ✓ {CLI_LINK} → {exec_start}")


@service_app.command("uninstall")
def uninstall() -> None:
    """Para y deshabilita el servicio, y borra la unidad (y el enlace del CLI si es nuestro)."""
    if not _is_root():
        typer.echo("Hacen falta permisos de root. Corré:\n")
        typer.echo("  sudo systemctl disable --now inaki")
        typer.echo(f"  sudo rm -f {UNIT_PATH}")
        typer.echo("  sudo systemctl daemon-reload")
        if CLI_LINK.is_symlink():
            typer.echo(f"  sudo rm {CLI_LINK}")
        return
    if UNIT_PATH.exists():
        _systemctl("disable", "--now", "inaki")
        UNIT_PATH.unlink()
        _systemctl("daemon-reload")
        typer.echo(f"Unidad {UNIT_PATH} eliminada.")
    else:
        typer.echo(f"No hay unidad en {UNIT_PATH}; nada que quitar.")
    if CLI_LINK.is_symlink():
        CLI_LINK.unlink()
        typer.echo(f"Enlace {CLI_LINK} eliminado.")
