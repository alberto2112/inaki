"""``inaki status`` — el estado de la instancia de un vistazo.

Está para cuando algo anda mal: cada sección falla por separado, una config rota no aborta
y consultar no crea ni migra nada en el home. Por eso no usa ``config_boundary`` (sale con
``sys.exit``) ni ``resolve_dirs`` (hace el bootstrap del home).
"""

from __future__ import annotations

import asyncio
import shutil
import socket
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import typer

from inaki.cli import _common
from inaki.cli.service import UNIT_NAME

if TYPE_CHECKING:
    from inaki.cli.client import DaemonClient
    from inaki.config import AgentConfig, GlobalConfig

_NEXT_TASKS = 3
_MEMINFO = Path("/proc/meminfo")
_UNIT_FIELDS = (
    "LoadState",
    "ActiveState",
    "SubState",
    "ActiveEnterTimestamp",
    "NRestarts",
    "ExecMainStatus",
    "MemoryCurrent",
)

_STATE_TEXT = {
    "ok": "en marcha",
    "retrying": "reintentando",
    "error": "con error",
    "stopped": "detenido",
    "unknown": "sin datos",
}

_T = TypeVar("_T")


@dataclass
class _Probe:
    """Corre cada sección y junta los errores en vez de cortar en el primero."""

    errors: list[str] = field(default_factory=list)

    def run(self, label: str, fn: Callable[[], _T], *catch: type[BaseException]) -> _T | None:
        try:
            return fn()
        except catch as exc:
            self.errors.append(f"{label}: {exc}")
            return None


def status(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Salida JSON."),
) -> None:
    """Muestra el estado general: servicio, daemon, canales, tareas, disco y memoria.

    Sale con 0 si el daemon responde y con 1 si no.
    """
    _common.reject_remote(ctx, "status")
    data = _collect()
    if as_json:
        _common.echo_json(data)
    else:
        _render(data)
    daemon = data["daemon"]
    if not (daemon and daemon["responde"]):
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Datos
# ---------------------------------------------------------------------------


def _collect() -> dict[str, Any]:
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.boundary import operator_errors
    from inaki.config.home import get_inaki_home
    from inaki.config.tolerance import ConfigIssues

    home = get_inaki_home()
    probe = _Probe()
    issues = ConfigIssues()
    config_errors = operator_errors()
    loaded = probe.run(
        "config", lambda: load_global_config(home / "config", issues=issues), *config_errors
    )
    global_cfg, global_raw = loaded if loaded else (None, {})
    # Un agente roto no impide preguntarle al daemon: su puerto sale del global.
    agents = (
        probe.run(
            "config",
            lambda: AgentRegistry(home / "agents", global_raw, issues=issues).list_regular(),
            *config_errors,
        )
        if global_cfg
        else None
    )
    client = _client(global_cfg) if global_cfg else None
    daemon = _daemon(global_cfg, client) if global_cfg and client else None
    live = _live_channels(client, probe) if client and daemon and daemon["responde"] else None
    db_errors = (sqlite3.Error, OSError, ValueError)
    return {
        "home": str(home),
        "servicio": probe.run("servicio", _service, OSError, subprocess.SubprocessError),
        "daemon": daemon,
        "red": {"hostname": socket.gethostname(), "ip": _local_ip()},
        "canales": (
            _channels(global_cfg, agents or [], live, probe)
            if global_cfg and (agents is not None or live is not None)
            else None
        ),
        "canales_en_vivo": live is not None,
        "tareas": (
            probe.run("tareas", lambda: _next_tasks(global_cfg), *db_errors) if global_cfg else None
        ),
        "disco": probe.run("disco", lambda: _disk(home), OSError),
        "memoria": probe.run("memoria", _memory, OSError, ValueError),
        "avisos_config": [str(issue) for issue in issues],
        "errores": probe.errors,
    }


def _client(global_cfg: "GlobalConfig") -> "DaemonClient":
    from inaki.cli.client import DaemonClient

    admin = global_cfg.admin
    return DaemonClient(f"http://{admin.host}:{admin.port}", admin.auth_key)


def _daemon(global_cfg: "GlobalConfig", client: "DaemonClient") -> dict[str, Any]:
    admin = global_cfg.admin
    return {"responde": client.health(), "host": admin.host, "puerto": admin.port}


def _service() -> dict[str, Any] | None:
    """La unidad según systemd, o ``None`` si la máquina no lo tiene."""
    try:
        done = subprocess.run(
            ["systemctl", "show", UNIT_NAME, f"--property={','.join(_UNIT_FIELDS)}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError:
        return None
    if done.returncode:
        raise OSError(done.stderr.strip() or f"systemctl salió con {done.returncode}")
    values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    return {
        "instalado": values.get("LoadState") != "not-found",
        "estado": values.get("ActiveState", ""),
        "subestado": values.get("SubState", ""),
        "desde": values.get("ActiveEnterTimestamp") or None,
        "reinicios": _int(values.get("NRestarts")),
        "ultimo_exit": _int(values.get("ExecMainStatus")),
        "memoria": _int(values.get("MemoryCurrent")),
    }


def _int(text: str | None) -> int | None:
    # systemd dice "[not set]", o el máximo de uint64 en versiones viejas.
    return int(text) if text and text.isdigit() and int(text) < 2**63 else None


def _local_ip() -> str | None:
    """La IP con la que esta máquina sale a la red; no manda ningún paquete."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: solo elige la ruta
            return str(probe.getsockname()[0])
        except OSError:
            return None


def _live_channels(client: "DaemonClient", probe: _Probe) -> list[dict[str, Any]] | None:
    """Lo que informa cada canal, o ``None`` si el daemon no lo puede decir."""
    import httpx

    from inaki.shared.errors import DaemonClientError, DaemonNotRunningError, DaemonTimeoutError

    try:
        answer = client.daemon_status()
    except DaemonClientError as exc:
        if exc.status_code != 404:  # 404: un daemon anterior a este endpoint
            probe.errors.append(f"canales: {exc}")
        return None
    except (DaemonNotRunningError, DaemonTimeoutError, httpx.HTTPError) as exc:
        probe.errors.append(f"canales: {exc}")
        return None
    return [
        {
            "canal": c["channel"],
            "agentes": sorted(c["agents"]),
            "estado": c["state"],
            "detalle": c["detail"],
        }
        for c in answer["channels"]
    ]


def _channels(
    global_cfg: "GlobalConfig",
    agents: "list[AgentConfig]",
    live: list[dict[str, Any]] | None,
    probe: _Probe,
) -> list[dict[str, Any]]:
    """Los canales, sin nombrar ninguno: lo que informa el daemon más lo encendido en la
    config que el daemon no tiene. Sin daemon, solo lo configurado."""
    from inaki.config.channels import registered_channels

    entries = list(live or [])
    for name in registered_channels():
        configured = {cfg.id for cfg in agents if cfg.is_channel_active(name)}
        same = [e for e in entries if e["canal"] == name]
        silent = [e for e in same if not e["agentes"]]
        if silent:  # no dijo a quién atiende: lo dice la config
            silent[0]["agentes"] = sorted(configured)
        missing = sorted(configured.difference(*(e["agentes"] for e in same)))
        if missing:
            detail = "el daemon no lo tiene: probá `inaki reload` o mirá `inaki logs`"
            entries.append(
                {
                    "canal": name,
                    "agentes": missing,
                    "estado": None,
                    "detalle": detail if live is not None else None,
                }
            )
    entries.sort(key=lambda e: e["canal"])  # estable: lo que falta queda tras lo vivo
    for entry in entries:
        if entry["canal"] == "gateway":  # las sesiones con no leídos son suyas
            entry["sesiones_no_leidas"] = probe.run(
                "sesiones", lambda: _unread_sessions(global_cfg), sqlite3.Error, OSError, ValueError
            )
            break
    return entries


def _unread_sessions(global_cfg: "GlobalConfig") -> int:
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.channels.gateway.wiring import build_session_admin

    listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
    if not Path(listener.db_filename).is_file():
        return 0
    admin = build_session_admin(
        listener.db_filename, {}, retention_hours=listener.event_retention_hours
    )
    return asyncio.run(admin.list_items(unread_only=True, limit=1)).total


def _next_tasks(global_cfg: "GlobalConfig") -> list[dict[str, Any]]:
    from inaki.scheduler.adapters.sqlite_repo import SQLiteSchedulerRepo
    from inaki.scheduler.domain.cron import resolve_timezone

    path = global_cfg.scheduler.db_filename
    if not Path(path).is_file():
        return []
    zone = resolve_timezone(global_cfg.user.timezone)
    repo = SQLiteSchedulerRepo(path, user_timezone=global_cfg.user.timezone)
    pending = [
        (task.next_run, task)
        for task in asyncio.run(repo.list_tasks())
        if task.enabled and task.next_run is not None
    ]
    pending.sort(key=lambda item: item[0])
    return [
        {
            "id": task.id,
            "nombre": task.name,
            "agente": task.created_by or None,
            "proxima": when.astimezone(zone).isoformat(),
        }
        for when, task in pending[:_NEXT_TASKS]
    ]


def _disk(home: Path) -> dict[str, int]:
    existing = next(p for p in (home, *home.parents) if p.exists())
    usage = shutil.disk_usage(existing)
    return {"libre": usage.free, "total": usage.total}


def _memory() -> dict[str, int] | None:
    """RAM de la máquina, o ``None`` donde no hay ``/proc``."""
    if not _MEMINFO.is_file():
        return None
    values = dict(line.split(":", 1) for line in _MEMINFO.read_text().splitlines() if ":" in line)
    kib = {name: int(values.get(name, "0").split()[0]) for name in ("MemAvailable", "MemTotal")}
    return {"libre": kib["MemAvailable"] * 1024, "total": kib["MemTotal"] * 1024}


# ---------------------------------------------------------------------------
# Texto
# ---------------------------------------------------------------------------


def _render(data: dict[str, Any]) -> None:
    rows = [
        ("Servicio", _service_text(data["servicio"])),
        ("Daemon", _daemon_text(data["daemon"])),
        ("Red", f"{data['red']['hostname']}  {data['red']['ip'] or 'sin red'}"),
        ("Disco", _space_text(data["disco"])),
        ("Memoria", _space_text(data["memoria"])),
        ("Home", data["home"]),
    ]
    for label, text in rows:
        typer.echo(f"{label.ljust(10)}{text}")

    source = "" if data["canales_en_vivo"] else " (según la config: sin datos del daemon)"
    typer.echo(f"\nCanales{source}")
    _echo_items(data["canales"], _channel_text, "ninguno encendido")
    typer.echo("\nPróximas tareas")
    _echo_items(data["tareas"], _task_text, "ninguna")
    if data["avisos_config"]:
        typer.echo("\nConfiguración ignorada")
        for issue in data["avisos_config"]:
            typer.echo(f"  {issue}")
    for error in data["errores"]:
        typer.echo(f"\nError en {error}", err=True)


def _echo_items(
    items: list[dict[str, Any]] | None, text: Callable[[dict[str, Any]], str], empty: str
) -> None:
    if items is None:
        typer.echo("  no disponible")
    elif not items:
        typer.echo(f"  {empty}")
    else:
        for item in items:
            typer.echo(f"  {text(item)}")


def _service_text(service: dict[str, Any] | None) -> str:
    if service is None:
        return "no disponible"
    if not service["instalado"]:
        return "no está instalado (inaki service install)"
    parts = [f"{service['estado']} ({service['subestado']})"]
    if service["desde"]:
        parts.append(f"desde {service['desde']}")
    if service["reinicios"]:
        parts.append(f"reinicios: {service['reinicios']}")
    if service["ultimo_exit"]:
        parts.append(f"último exit: {service['ultimo_exit']}")
    if service["memoria"] is not None:
        parts.append(f"usa {_size(service['memoria'])}")
    return "  ".join(parts)


def _daemon_text(daemon: dict[str, Any] | None) -> str:
    if daemon is None:
        return "sin comprobar: no pude leer su puerto de la config"
    answer = "responde" if daemon["responde"] else "no responde"
    return f"{answer}  admin en {daemon['host']}:{daemon['puerto']}"


def _channel_text(channel: dict[str, Any]) -> str:
    parts = [channel["canal"].ljust(9)]
    if channel["estado"] is not None:
        parts.append(_STATE_TEXT.get(channel["estado"], channel["estado"]).ljust(12))
    parts.append(f"agentes: {', '.join(channel['agentes']) or '?'}")
    if channel["detalle"]:
        parts.append(channel["detalle"])
    unread = channel.get("sesiones_no_leidas")
    if unread:
        parts.append(f"{unread} " + ("sesión no leída" if unread == 1 else "sesiones no leídas"))
    return "  ".join(parts)


def _task_text(task: dict[str, Any]) -> str:
    when = datetime.fromisoformat(task["proxima"]).strftime("%Y-%m-%d %H:%M")
    owner = f"  ({task['agente']})" if task["agente"] else ""
    return f"{when}  [{task['id']}] {_common.printable(task['nombre'])}{owner}"


def _space_text(space: dict[str, int] | None) -> str:
    if space is None:
        return "no disponible"
    used = 100 * (space["total"] - space["libre"]) // max(space["total"], 1)
    return f"{_size(space['libre'])} libres de {_size(space['total'])} ({used}% en uso)"


def _size(size: float) -> str:
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
