"""Config del canal gateway: ``channels.gateway`` (por agente) y ``listeners.gateway`` (global).

El módulo ``inaki.config`` NO conoce este canal: el composition root lo registra con
``register()`` y el loader, la introspección y ``config-reference.md`` lo descubren por
el registro. Declarar ``channels.gateway`` en un agente lo hace alcanzable desde la app Y
abre el listener (no hay ``enabled``): quien configura el bloque quiere usar el agente
desde una app cliente.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field

from inaki.config.channels import register_channel
from inaki.config.schema._base import RuntimePath, _ConfigBaseModel

logger = logging.getLogger(__name__)

OLD_NAME = "android"
"""Nombre del canal hasta 2026-12 (nota ``canal-gateway`` en ``migraciones.md``)."""


class GatewayAgentConfig(_ConfigBaseModel):
    """
    Bloque ``channels.gateway`` de un agente.

    Su sola presencia hace al agente alcanzable desde las apps cliente (hoy, la de Android): aparece en
    ``GET /v1/me`` de los usuarios que lo tienen permitido. Sin este bloque el agente
    no existe para la app. Declararlo en al menos un agente abre además el listener
    HTTP global (``listeners.gateway``).
    """

    add_llm_timestamp: bool = False
    """Si ``True``, el prompt antepone la fecha y hora a cada mensaje del usuario que
    llega por este canal, para que el modelo razone sobre el tiempo. Apagado por
    defecto: la app ya muestra la hora y cada mensaje del prompt cuesta tokens."""


class GatewayListenerConfig(_ConfigBaseModel):
    """
    Bloque ``listeners.gateway`` de ``global.yaml``: el servidor HTTP de las apps cliente.

    Recurso HARNESS-GLOBAL: un único listener por proceso, compartido por todos los
    agentes que declaran ``channels.gateway``. El bloque entero es opcional: si algún
    agente declara el canal y este bloque falta, el listener arranca con estos
    defaults. El servidor no conoce su propia URL pública: la app guarda la dirección
    que el usuario escribe a mano, así que no hay ``public_url``.

    Pensado para ir detrás de un túnel (cloudflared) que apunta a ``host:port``.
    """

    model_config = ConfigDict(validate_default=True)  # RuntimePath en los defaults

    host: str = "127.0.0.1"
    """Dirección en la que escucha el listener. El default es el loopback: el túnel
    (cloudflared) corre en la misma máquina y apunta acá, así que nada más llega al
    puerto. Un valor no loopback (``0.0.0.0``, una IP de la LAN) expone el servicio
    directamente: la cabecera ``CF-Connecting-IP`` deja de ser confiable (cualquiera
    podría falsearla), así que el rate limit pasa a usar la IP del socket. El arranque
    lo avisa con un WARNING."""

    port: int = Field(default=6510, ge=1, le=65535)
    """Puerto TCP del listener (1..65535). El default no choca con el admin del daemon
    (6497), con ``inaki config web`` (6498) ni con el puerto de ejemplo del broadcast
    de Telegram (6499). Si está ocupado el arranque del canal
    falla con un error que lo nombra: no se degrada a otro puerto."""

    max_upload_mb: int = Field(default=50, gt=0)
    """Tamaño máximo, en MB, de un fichero subido desde la app (foto, audio,
    documento). Debe quedar por debajo del tope de 100 MB que Cloudflare impone a
    cada petición. Debe ser mayor que 0."""

    max_agent_file_mb: int = Field(default=50, gt=0)
    """Tamaño máximo, en MB, de un fichero que el agente entrega a la app con la tool
    ``send_file`` (cada fichero de un álbum cuenta por separado). Pasado el tope la tool
    falla sin entregar nada y el error nombra el límite. Solo rige para el gateway:
    Telegram tiene sus propios límites. Debe ser mayor que 0."""

    rate_limit_per_minute: int = Field(default=60, gt=0)
    """Peticiones por minuto y por IP de cliente a cualquier ruta de ``/v1``. La IP
    sale de ``CF-Connecting-IP`` si viene en la petición y, si no, del socket; con un
    ``host`` no loopback la cabecera se ignora y manda siempre el socket. Superado
    el límite se responde 429 hasta que pasa la ventana. ``/v1/pair`` aplica además un
    límite propio más estricto y fijo. Debe ser mayor que 0."""

    sse_heartbeat_seconds: int = Field(default=20, gt=0)
    """Cada cuántos segundos se envía un latido por la conexión de eventos (SSE) para
    que el túnel y los proxies no la cierren por inactividad. Debe ser mayor que 0."""

    event_retention_hours: int = Field(default=72, gt=0)
    """Horas que se conservan los eventos durables para que una app reconectada los
    recupere con ``Last-Event-ID``. Pasado ese plazo la app recibe un ``resync`` y
    vuelve a leer el estado completo. Debe ser mayor que 0."""

    ephemeral_attachment_ttl_hours: int = Field(default=24, gt=0)
    """Horas de vida de un adjunto subido en un chat efímero. Pasado el plazo se borra
    del disco: el contexto efímero solo existe en el dispositivo. Debe ser mayor
    que 0."""

    tls_dir: RuntimePath = "data/gateway_tls"
    """Directorio del certificado TLS autofirmado del listener (``cert.pem`` y
    ``key.pem``). Se genera al primer arranque y se reutiliza: el QR de emparejamiento
    lleva su huella (pin) y la app solo acepta esa clave. Borrarlo cambia la clave y
    obliga a emparejar otra vez cada dispositivo. Relativo al home de instancia."""

    db_filename: RuntimePath = "data/gateway.db"
    """Fichero SQLite del canal (dispositivos emparejados, sesiones y eventos).

    Relativo al home de instancia; se reancla con ``--home`` / ``INAKI_HOME``. Un
    path absoluto se usa tal cual. Del token de cada dispositivo solo se guarda su
    hash."""


def migrate_android_to_gateway_keys(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: ``channels.android`` → ``channels.gateway`` y
    ``listeners.android`` → ``listeners.gateway``.

    El canal se llamaba ``android`` aunque su API sirve a cualquier app cliente
    (2026-12, ``canal-gateway``). Como una clave desconocida aborta el arranque, la
    migración renombra las claves en ``global.yaml`` (``channels`` y ``listeners``) y en
    el ``config.yaml`` de cada carpeta de ``agents/main/`` y ``agents/sub/``. También
    cambia el nombre donde la config lo guarda como VALOR: la lista
    ``memories.consolidation.channels_infused`` y ``scheduler.channel_fallback`` (la clave
    de ``overrides`` y los destinos ``android:<x>``). El bloque conserva su lugar, su
    contenido y sus comentarios (ruamel). Si un mapa tiene los dos
    nombres, no adivina: deja el fichero intacto y loguea un ERROR (el arranque falla
    después por la clave desconocida). Idempotente: sin la clave vieja no toca el fichero.
    """
    from ruamel.yaml import YAML

    from inaki.config.loader import (
        CONFIG_FILENAME,
        MAIN_DIRNAME,
        SUB_DIRNAME,
        list_agent_dirs,
    )

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    layers: list[tuple[Path, tuple[str, ...]]] = [
        (config_dir / "global.yaml", ("channels", "listeners"))
    ]
    for directory in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        layers.extend(
            (folder / CONFIG_FILENAME, ("channels",)) for folder in list_agent_dirs(directory)
        )
    for path, sections in layers:
        _migrate_keys(yaml_rt, path, sections)


def _migrate_keys(yaml_rt: Any, path: Path, sections: tuple[str, ...]) -> None:
    if not path.exists():
        return
    try:
        data = yaml_rt.load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.error("Migración canal gateway: no se pudo leer %s (%s)", path, exc)
        return
    if not isinstance(data, dict):
        return
    mappings = {
        section: data[section]
        for section in sections
        if isinstance(data.get(section), dict) and OLD_NAME in data[section]
    }
    infused = _channels_infused(data)
    fallback = _channel_fallback(data)
    if not mappings and infused is None and fallback is None:
        return
    conflicts = [s for s, mapping in mappings.items() if "gateway" in mapping]
    overrides = fallback.get("overrides") if fallback is not None else None
    if isinstance(overrides, dict) and OLD_NAME in overrides and "gateway" in overrides:
        conflicts.append("scheduler.channel_fallback.overrides")
        mappings["scheduler.channel_fallback.overrides"] = overrides
    if conflicts:
        logger.error(
            "Migración canal gateway: %s tiene a la vez %s. Dejá solo '%s.gateway' "
            "con el contenido que corresponda.",
            path,
            ", ".join(f"{s}.{OLD_NAME} y {s}.gateway" for s in conflicts),
            conflicts[0],
        )
        return
    changes = [f"{s}.{OLD_NAME} → {s}.gateway" for s in mappings]
    for mapping in mappings.values():
        _rename_key(mapping, OLD_NAME, "gateway")
    if infused is not None:
        for i, channel in enumerate(infused):
            if channel == OLD_NAME:
                infused[i] = "gateway"
        changes.append(f"'{OLD_NAME}' → 'gateway' en memories.consolidation.channels_infused")
    if fallback is not None:
        _migrate_fallback(fallback)
        changes.append(f"'{OLD_NAME}' → 'gateway' en scheduler.channel_fallback")
    try:
        with path.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
    except OSError as exc:
        logger.error("Migración canal gateway: no se pudo escribir %s (%s)", path, exc)
        return
    logger.info("Migración canal gateway: %s renombrado en %s.", ", ".join(changes), path)


def _channel_fallback(data: dict) -> Any:
    """``scheduler.channel_fallback`` (solo del global) si nombra el canal viejo: como
    clave de ``overrides`` o como prefijo ``android:`` de un destino."""
    scheduler = data.get("scheduler")
    fallback = scheduler.get("channel_fallback") if isinstance(scheduler, dict) else None
    if not isinstance(fallback, dict):
        return None
    overrides = fallback.get("overrides")
    targets = [fallback.get("default")]
    if isinstance(overrides, dict):
        if OLD_NAME in overrides:
            return fallback
        targets.extend(overrides.values())
    old = any(isinstance(d, str) and d.startswith(f"{OLD_NAME}:") for d in targets)
    return fallback if old else None


def _migrate_fallback(fallback: Any) -> None:
    prefix = f"{OLD_NAME}:"
    default = fallback.get("default")
    if isinstance(default, str) and default.startswith(prefix):
        fallback["default"] = "gateway:" + default[len(prefix) :]
    overrides = fallback.get("overrides")
    if not isinstance(overrides, dict):
        return
    for key, target in list(overrides.items()):
        if isinstance(target, str) and target.startswith(prefix):
            overrides[key] = "gateway:" + target[len(prefix) :]
    if OLD_NAME in overrides:
        _rename_key(overrides, OLD_NAME, "gateway")


def _channels_infused(data: dict) -> Any:
    """La lista ``memories.consolidation.channels_infused`` si nombra el canal viejo."""
    memories = data.get("memories")
    consolidation = memories.get("consolidation") if isinstance(memories, dict) else None
    items = consolidation.get("channels_infused") if isinstance(consolidation, dict) else None
    return items if isinstance(items, list) and OLD_NAME in items else None


def _rename_key(mapping: Any, old: str, new_value: str) -> None:
    """Renombra ``viejo`` a ``nuevo`` en su misma posición, con su comentario."""
    position = list(mapping).index(old)
    value = mapping[old]
    comment = mapping.ca.items.pop(old, None) if hasattr(mapping, "ca") else None
    del mapping[old]
    mapping.insert(position, new_value, value)
    if comment is not None:
        mapping.ca.items[new_value] = comment


def register() -> None:
    """Registra ``channels.gateway`` y ``listeners.gateway`` en el módulo de config."""
    register_channel(
        "gateway",
        GatewayAgentConfig,
        global_model=GatewayListenerConfig,
        migrations=(migrate_android_to_gateway_keys,),
    )
