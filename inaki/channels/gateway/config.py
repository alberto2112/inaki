"""Config del canal gateway: ``channels.gateway`` (por agente) y ``listeners.gateway`` (global).

El módulo ``inaki.config`` NO conoce este canal: el composition root lo registra con
``registrar()`` y el loader, la introspección y ``config-reference.md`` lo descubren por
el registro. Declarar ``channels.gateway`` en un agente lo hace alcanzable desde la app Y
abre el listener (no hay ``enabled``): quien configura el bloque quiere usar el agente
desde una app cliente.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field

from inaki.config.channels import registrar_canal
from inaki.config.schema._base import RuntimePath, _ConfigBaseModel

logger = logging.getLogger(__name__)

NOMBRE_VIEJO = "android"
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
        listar_carpetas_de_agente,
    )

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    capas: list[tuple[Path, tuple[str, ...]]] = [
        (config_dir / "global.yaml", ("channels", "listeners"))
    ]
    for directorio in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        capas.extend(
            (carpeta / CONFIG_FILENAME, ("channels",))
            for carpeta in listar_carpetas_de_agente(directorio)
        )
    for path, secciones in capas:
        _migrar_claves(yaml_rt, path, secciones)


def _migrar_claves(yaml_rt: Any, path: Path, secciones: tuple[str, ...]) -> None:
    if not path.exists():
        return
    try:
        data = yaml_rt.load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.error("Migración canal gateway: no se pudo leer %s (%s)", path, exc)
        return
    if not isinstance(data, dict):
        return
    mapas = {
        seccion: data[seccion]
        for seccion in secciones
        if isinstance(data.get(seccion), dict) and NOMBRE_VIEJO in data[seccion]
    }
    infused = _channels_infused(data)
    fallback = _channel_fallback(data)
    if not mapas and infused is None and fallback is None:
        return
    choques = [s for s, mapa in mapas.items() if "gateway" in mapa]
    overrides = fallback.get("overrides") if fallback is not None else None
    if isinstance(overrides, dict) and NOMBRE_VIEJO in overrides and "gateway" in overrides:
        choques.append("scheduler.channel_fallback.overrides")
        mapas["scheduler.channel_fallback.overrides"] = overrides
    if choques:
        logger.error(
            "Migración canal gateway: %s tiene a la vez %s. Dejá solo '%s.gateway' "
            "con el contenido que corresponda.",
            path,
            ", ".join(f"{s}.{NOMBRE_VIEJO} y {s}.gateway" for s in choques),
            choques[0],
        )
        return
    cambios = [f"{s}.{NOMBRE_VIEJO} → {s}.gateway" for s in mapas]
    for mapa in mapas.values():
        _renombrar_clave(mapa, NOMBRE_VIEJO, "gateway")
    if infused is not None:
        for i, canal in enumerate(infused):
            if canal == NOMBRE_VIEJO:
                infused[i] = "gateway"
        cambios.append(f"'{NOMBRE_VIEJO}' → 'gateway' en memories.consolidation.channels_infused")
    if fallback is not None:
        _migrar_fallback(fallback)
        cambios.append(f"'{NOMBRE_VIEJO}' → 'gateway' en scheduler.channel_fallback")
    try:
        with path.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
    except OSError as exc:
        logger.error("Migración canal gateway: no se pudo escribir %s (%s)", path, exc)
        return
    logger.info("Migración canal gateway: %s renombrado en %s.", ", ".join(cambios), path)


def _channel_fallback(data: dict) -> Any:
    """``scheduler.channel_fallback`` (solo del global) si nombra el canal viejo: como
    clave de ``overrides`` o como prefijo ``android:`` de un destino."""
    scheduler = data.get("scheduler")
    fallback = scheduler.get("channel_fallback") if isinstance(scheduler, dict) else None
    if not isinstance(fallback, dict):
        return None
    overrides = fallback.get("overrides")
    destinos = [fallback.get("default")]
    if isinstance(overrides, dict):
        if NOMBRE_VIEJO in overrides:
            return fallback
        destinos.extend(overrides.values())
    viejo = any(isinstance(d, str) and d.startswith(f"{NOMBRE_VIEJO}:") for d in destinos)
    return fallback if viejo else None


def _migrar_fallback(fallback: Any) -> None:
    prefijo = f"{NOMBRE_VIEJO}:"
    default = fallback.get("default")
    if isinstance(default, str) and default.startswith(prefijo):
        fallback["default"] = "gateway:" + default[len(prefijo) :]
    overrides = fallback.get("overrides")
    if not isinstance(overrides, dict):
        return
    for clave, destino in list(overrides.items()):
        if isinstance(destino, str) and destino.startswith(prefijo):
            overrides[clave] = "gateway:" + destino[len(prefijo) :]
    if NOMBRE_VIEJO in overrides:
        _renombrar_clave(overrides, NOMBRE_VIEJO, "gateway")


def _channels_infused(data: dict) -> Any:
    """La lista ``memories.consolidation.channels_infused`` si nombra el canal viejo."""
    memories = data.get("memories")
    consolidation = memories.get("consolidation") if isinstance(memories, dict) else None
    lista = consolidation.get("channels_infused") if isinstance(consolidation, dict) else None
    return lista if isinstance(lista, list) and NOMBRE_VIEJO in lista else None


def _renombrar_clave(mapa: Any, viejo: str, nuevo: str) -> None:
    """Renombra ``viejo`` a ``nuevo`` en su misma posición, con su comentario."""
    posicion = list(mapa).index(viejo)
    valor = mapa[viejo]
    comentario = mapa.ca.items.pop(viejo, None) if hasattr(mapa, "ca") else None
    del mapa[viejo]
    mapa.insert(posicion, nuevo, valor)
    if comentario is not None:
        mapa.ca.items[nuevo] = comentario


def registrar() -> None:
    """Registra ``channels.gateway`` y ``listeners.gateway`` en el módulo de config."""
    registrar_canal(
        "gateway",
        GatewayAgentConfig,
        modelo_global=GatewayListenerConfig,
        migraciones=(migrate_android_to_gateway_keys,),
    )
