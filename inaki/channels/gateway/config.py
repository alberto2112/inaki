"""Config del canal gateway: ``channels.gateway`` (por agente) y ``listeners.gateway`` (global).

El módulo ``inaki.config`` NO conoce este canal: el composition root lo registra con
``register()`` y el loader, la introspección y ``config-reference.md`` lo descubren por
el registro. ``channels.gateway.enabled: true`` en un agente lo hace alcanzable desde la
app Y abre el listener. ``listeners.gateway`` no tiene interruptor propio: configura el
servidor, no decide si arranca.
"""

from __future__ import annotations

import logging

from pydantic import ConfigDict, Field

from inaki.config.channels import register_channel
from inaki.config.schema._base import DataPath, RuntimePath, _ConfigBaseModel

logger = logging.getLogger(__name__)


class GatewayAgentConfig(_ConfigBaseModel):
    """
    Bloque ``channels.gateway`` de un agente.

    Con ``enabled: true`` el agente es alcanzable desde las apps cliente (hoy, la de
    Android): aparece en ``GET /v1/me`` de los usuarios que lo tienen permitido. Apagado,
    el agente no existe para la app. Basta un agente encendido para que se abra el listener
    HTTP global (``listeners.gateway``).
    """

    enabled: bool = False
    """Hace al agente alcanzable desde las apps cliente. Apagado por defecto: el bloque
    puede existir sin encender nada, por ejemplo en ``global.yaml`` como defaults.

    Se hereda del global campo a campo: ``true`` en ``global.yaml`` ofrece TODOS los agentes
    principales en la app, y cada uno puede salirse con ``enabled: false`` en su
    ``config.yaml``."""

    add_llm_timestamp: bool = False
    """Si ``True``, el prompt antepone la fecha y hora a cada mensaje del usuario que
    llega por este canal, para que el modelo razone sobre el tiempo. Apagado por
    defecto: la app ya muestra la hora y cada mensaje del prompt cuesta tokens."""


class GatewayListenerConfig(_ConfigBaseModel):
    """
    Bloque ``listeners.gateway`` de ``global.yaml``: el servidor HTTP de las apps cliente.

    Recurso HARNESS-GLOBAL: un único listener por proceso, compartido por todos los
    agentes con ``channels.gateway.enabled: true``. El bloque entero es opcional: si algún
    agente enciende el canal y este bloque falta, el listener arranca con estos
    defaults. El servidor no conoce su propia URL pública: la app guarda la dirección
    que el usuario escribe a mano (o la que trae el QR del primer arranque por navegador,
    tomada de la dirección con la que se abrió esa página), así que no hay ``public_url``.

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

    max_agent_file_mb: int = Field(default=150, gt=0)
    """Tamaño máximo, en MB, de un fichero que el agente entrega a la app con las tools
    ``send_file`` (cada fichero de un álbum cuenta por separado), ``send_artifact`` (el
    ``.iart`` ya empaquetado) y ``backup`` (el ZIP de una copia). No es el tope de 100 MB
    de Cloudflare: ese rige para cada petición (las subidas, ``max_upload_mb``) y la app
    recibe estos ficheros descargándolos. Cada entrega se copia al almacén del gateway,
    así que ocupa su tamaño en disco otra vez. Pasado el tope la tool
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

    db_filename: DataPath = "gateway.db"
    """Fichero SQLite del canal (dispositivos emparejados, sesiones y eventos).

    Relativo a ``app.data_dir`` (``<home>/data`` por defecto); un path absoluto se
    usa tal cual. Del token de cada dispositivo solo se guarda su
    hash."""


def register() -> None:
    """Registra ``channels.gateway`` y ``listeners.gateway`` en el módulo de config."""
    register_channel(
        "gateway",
        GatewayAgentConfig,
        global_model=GatewayListenerConfig,
    )
