"""Config del canal Telegram: sección del schema, migraciones y validaciones propias.

El módulo ``inaki.config`` NO conoce este canal: el composition root lo registra con
``register()`` (modelo + migraciones + validaciones), y el loader, la introspección
y el generador de docs lo descubren por el registro. Un canal = un paquete.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from inaki.config.channels import register_channel
from inaki.config.schema._base import _ConfigBaseModel
from inaki.shared.errors import ConfigError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from inaki.config.schema.root import AgentConfig


class BroadcastServerConfig(_ConfigBaseModel):
    """Rol **server** del broadcast: esta instancia escucha conexiones entrantes."""

    port: int = Field(ge=1024, le=65535)
    """Puerto TCP en el que escucha el servidor (1024..65535). Escucha en todas
    las interfaces de la LAN (``0.0.0.0``)."""


class BroadcastClientConfig(_ConfigBaseModel):
    """Rol **client** del broadcast: esta instancia se conecta a un server remoto."""

    host: str
    """Dirección IP o hostname del servidor (sin puerto — ese va en ``port``)."""

    port: int = Field(ge=1024, le=65535)
    """Puerto TCP del servidor remoto (1024..65535)."""


class BroadcastEmitConfig(_ConfigBaseModel):
    """Flags por agente que controlan qué tipos de eventos se emiten al broadcast.

    Cada flag corresponde a un ``event_type`` del ``BroadcastMessage``:

    - ``assistant_response`` (default ``True``): respuestas del LLM tras un turno.
      Backward-compat con el comportamiento original del broadcast.
    - ``user_input_voice`` (default ``False``): transcripciones de audio. El admin
      lo activa en UN bot del grupo con capacidad de transcripción para evitar
      duplicados.
    - ``user_input_photo`` (default ``False``): descripciones de foto. El admin
      lo activa en UN bot del grupo con capacidad de visión.

    El modelo es ``strict=True`` para rechazar coerciones implícitas (e.g.,
    string ``"yes"`` o entero ``2`` no-booleano).
    """

    model_config = {"strict": True}

    assistant_response: bool = True
    """Si ``True``, emite ``event_type="assistant_response"`` tras cada turno LLM en grupos."""

    user_input_voice: bool = False
    """Si ``True``, emite ``event_type="user_input_voice"`` tras transcribir un audio."""

    user_input_photo: bool = False
    """Si ``True``, emite ``event_type="user_input_photo"`` tras procesar una foto."""


class BroadcastConfig(_ConfigBaseModel):
    """
    Config del **transporte** de broadcast TCP entre instancias de Inaki.

    Esta clase modela SOLO la capa de red (topología + emisión de eventos). El
    **comportamiento del bot en grupos** (``behavior``, ``bot_username``,
    ``rate_limiter``, ``rate_limiter_window``) NO vive acá: vive en
    ``TelegramGroupsConfig`` (``channels.telegram.groups``), porque aplica a
    cualquier grupo — haya o no broadcast TCP activo. Mezclar ambos forzaba a
    levantar el transporte solo para configurar cómo responde el bot.

    El rol se declara con bloques nombrados: ``server`` (esta instancia escucha)
    XOR ``client`` (esta instancia se conecta). El rol y sus campos son la misma
    cosa — no existe un ``mode`` aparte que pueda desincronizarse del bloque.
    ``auth`` es el secreto HMAC compartido, único para ambos roles (el del
    client DEBE coincidir con el del server).

    Validaciones (solo con ``enabled=True``; apagado no se exige topología):
    - ``server`` y ``client`` son mutuamente excluyentes, y uno debe estar.
    - ``auth`` es obligatorio.
    - Los rangos de puerto (1024..65535) los validan los sub-modelos.
    """

    enabled: bool = True
    """Kill-switch del transporte. ``False`` = el bloque queda escrito pero no se
    levanta ningún adapter TCP (y no se exige topología ni auth)."""

    auth: str | None = Field(default=None, json_schema_extra={"secret": True})
    """Secreto HMAC-SHA256 compartido entre server y clients. Obligatorio cuando
    ``enabled=True`` (default)."""

    server: BroadcastServerConfig | None = None
    """Rol server: esta instancia escucha en ``server.port``. XOR con ``client``."""

    client: BroadcastClientConfig | None = None
    """Rol client: esta instancia se conecta a ``client.host:client.port``. XOR con ``server``."""

    emit: BroadcastEmitConfig = BroadcastEmitConfig()
    """Flags que controlan qué tipos de eventos se emiten al broadcast.
    Sin override usa los defaults: solo ``assistant_response`` activo."""

    @model_validator(mode="after")
    def _validate_topology(self) -> "BroadcastConfig":
        """Valida server XOR client + auth obligatorio. Con ``enabled=False`` no
        se exige nada: el bloque puede quedar incompleto mientras está apagado."""
        if not self.enabled:
            return self

        has_server = self.server is not None
        has_client = self.client is not None

        if has_server and has_client:
            raise ValueError(
                "BroadcastConfig: 'server' y 'client' son mutuamente excluyentes — "
                "un nodo no puede ser servidor y cliente simultáneamente."
            )

        if not has_server and not has_client:
            raise ValueError(
                "BroadcastConfig: debe definirse el bloque 'server' (esta instancia "
                "escucha) o 'client' (esta instancia se conecta) — no pueden estar "
                "ambos ausentes. Para apagar el transporte sin borrar el bloque, "
                "usá 'enabled: false'."
            )

        if self.auth is None:
            raise ValueError("BroadcastConfig: 'auth' (secreto HMAC compartido) es obligatorio.")

        return self


class TelegramGroupsConfig(_ConfigBaseModel):
    """
    Config tipada del comportamiento del bot en chats grupales.

    Cubre dos cosas:
    - **Timing/reacciones** (``min_delay_response``, ``max_delay_response``,
      ``reactions``): opcionales, ``None`` = "heredar del padre" (``reactions``)
      o "usar default del módulo" (delays).
    - **Política de respuesta** (``behavior``, ``bot_username``, ``rate_limiter``,
      ``rate_limiter_window``): cómo decide el bot responder en un grupo. Antes
      vivían en ``BroadcastConfig``, lo que obligaba a levantar el transporte TCP
      solo para configurarlos. Ahora aplican a cualquier grupo, con o sin broadcast.
    """

    min_delay_response: float | None = None
    """Delay mínimo (segundos) antes de flushar el buffer de grupo al LLM. ``None`` → default del módulo."""

    max_delay_response: float | None = None
    """Delay máximo (segundos) antes de flushar el buffer. ``None`` → default del módulo."""

    reactions: bool | None = None
    """Override del flag ``channels.telegram.reactions`` para chats grupales. ``None`` → hereda del padre."""

    behavior: Literal["listen", "mention", "autonomous"] = "mention"
    """
    Modo de comportamiento en grupos:
    - ``listen`` → nunca invoca el LLM, solo escucha.
    - ``mention`` → invoca el LLM solo si el mensaje menciona al bot o responde a
      uno suyo (también en el caption de una foto, audio o álbum).
    - ``autonomous`` → invoca el LLM ante cualquier mensaje (sujeto a rate limiter).

    En los tres modos, todo lo que se dice en el grupo (texto, fotos analizadas,
    audios transcriptos) se guarda en el historial aunque no invoque al LLM: cuando
    por fin se le habla, el agente tiene el contexto (hasta donde llegue
    ``chat_history.max_messages``). Lo que menciona o responde a OTRO se descarta.
    En ``mention``, la búsqueda de tools, skills y knowledge usa solo los mensajes
    dirigidos al bot; el resto le llega como conversación.
    """

    bot_username: str | None = None
    """Username del bot Telegram (sin ``@``) para detección de menciones en modo ``mention``."""

    rate_limiter: int = 5
    """Intervenciones SEGUIDAS que el agente puede hacer en un chat sin que hable un humano.

    Cuenta lo que el agente EMITE, no lo que le llega: un turno que termina en
    ``__SKIP__`` no gasta presupuesto, y varios mensajes coalescidos en un mismo
    flush son UNA intervención. Al llegar a este número, el agente entra en
    cooldown por ``rate_limiter_window`` segundos. Un mensaje humano —nativo o
    ``user_input_*`` por broadcast— pone el contador en cero y levanta el
    cooldown al instante."""

    rate_limiter_window: int = 30
    """Duración del cooldown en segundos, contado desde la última intervención. Default 30s.

    No es una ventana de pared: el reloj lo arranca el agente al agotar sus
    ``rate_limiter`` intervenciones seguidas, no el primer mensaje que le llegue.
    Es el único re-armado que no necesita un humano, así que fija el caudal
    máximo de un intercambio bot-a-bot sin nadie presente: ``rate_limiter``
    respuestas por cada ``rate_limiter_window``. Para grupos con
    ``behavior='autonomous'`` se recomienda 300s (5min) o más."""

    @model_validator(mode="after")
    def _validate_delays(self) -> "TelegramGroupsConfig":
        if (
            self.min_delay_response is not None
            and self.max_delay_response is not None
            and self.min_delay_response > self.max_delay_response
        ):
            raise ValueError(
                f"TelegramGroupsConfig: min_delay_response ({self.min_delay_response}) "
                f"no puede ser mayor que max_delay_response ({self.max_delay_response})."
            )
        if self.min_delay_response is not None and self.min_delay_response < 0:
            raise ValueError(
                f"TelegramGroupsConfig: min_delay_response debe ser >= 0, recibido: {self.min_delay_response}."
            )
        if self.max_delay_response is not None and self.max_delay_response < 0:
            raise ValueError(
                f"TelegramGroupsConfig: max_delay_response debe ser >= 0, recibido: {self.max_delay_response}."
            )
        return self


class TelegramChannelConfig(_ConfigBaseModel):
    """
    Config tipada del canal Telegram.

    Tuvo ``extra="allow"`` mientras el bloque no se validaba al cargar: sin
    validación, rechazar lo desconocido habría roto configs sin dar un
    diagnóstico útil. Desde que el canal se valida contra el registro de canales,
    un campo que no está acá es un typo y se rechaza como en el resto del schema.
    """

    enabled: bool = False
    """Enciende el bot de Telegram del agente. Apagado por defecto: el bloque puede existir
    sin encender nada, por ejemplo en ``global.yaml`` como defaults para todos los agentes.

    Se hereda del global campo a campo y cada agente lo pisa. Con ``true`` hace falta un
    ``token``: sin él la carga aborta nombrando al agente. Cada bot necesita su propio
    token, así que lo normal es encenderlo en el agente y no en el global."""

    token: str = Field(default="", json_schema_extra={"secret": True})
    """Token del bot de Telegram (BotFather). Obligatorio con ``enabled: true``."""

    allowed_chat_ids: list[int] = Field(default_factory=list)
    """IDs de grupos autorizados. Lista vacía = el bot NO responde en grupos (solo
    chats privados). En un grupo autorizado cualquier usuario puede interactuar:
    quién habla por privado lo decide el vínculo de identidad (``inaki users``)."""

    reactions: bool = False
    """Si True, el bot envía una reacción emoji tras procesar un mensaje."""

    add_llm_timestamp: bool = False
    """Si True, ``RunAgentUseCase`` antepone ``[YYYY-MM-DD HH:MM:SS TZ] `` al
    ``content`` de cada mensaje USER (privados y grupos) antes de armar el
    prompt para el LLM; en un grupo, cada mensaje del bloque lleva su propia
    hora. Las respuestas del asistente NO lo llevan: el modelo las imitaría y
    contestaría con un timestamp delante. Default ``False`` para mantener
    compatibilidad. El timestamp sale del ``Message.timestamp`` ya persistido
    en la DB; no se duplica en el ``content`` almacenado."""

    broadcast: BroadcastConfig | None = None
    """Config del canal de broadcast entre instancias. None = broadcast inactivo."""

    groups: TelegramGroupsConfig | None = None
    """Config específica para chats grupales (delays, override de reactions). None = todos los defaults."""


# ---------------------------------------------------------------------------
# Acceso tipado desde un AgentConfig
# ---------------------------------------------------------------------------


def telegram_config(cfg: AgentConfig) -> TelegramChannelConfig | None:
    """Bloque ``channels.telegram`` tipado del agente, o ``None`` si no lo declara."""
    return cfg.channel("telegram", TelegramChannelConfig)


def active_telegram_config(cfg: AgentConfig) -> TelegramChannelConfig | None:
    """Como ``telegram_config``, pero ``None`` también si el canal está apagado."""
    return cfg.active_channel("telegram", TelegramChannelConfig)


# ---------------------------------------------------------------------------
# Avisos sobre el YAML crudo del agente (corren al cargar su config)
# ---------------------------------------------------------------------------

# Único path donde el wiring LEE el bloque de broadcast. Cualquier otro lugar
# donde el operador lo escriba se descarta sin efecto.
_VALID_BROADCAST_PATH = "channels.telegram.broadcast"


def warn_stray_broadcast(agent_id: str, merged: dict) -> None:
    """Avisa si hay un bloque ``broadcast:`` en un nivel del YAML que nadie lee.

    ``_wire_broadcast_for_agent`` solo mira ``channels.telegram.broadcast``.
    Caso real: un `broadcast:` fuera de `channels.telegram` con la topología
    vieja (`port:` suelto). Ni el error de validación llegó a emitirse, porque
    el bloque nunca alcanzó el parser.

    Quedan dos ubicaciones equivocadas, y desde que ``AgentConfig`` valida los
    canales ya no se tratan igual:

    - **Raíz del agente**: ``assemble_agent_config`` solo copia ``channels``, así
      que el bloque se descarta sin que nada lo mire. Este warning es la ÚNICA
      señal — sigue siendo imprescindible.
    - **``channels.broadcast``**: ahora es un canal desconocido y la validación
      lo rechaza con su path. El warning corre antes y agrega lo que el error no
      sabe: cuál es el path válido.
    """
    stray = []
    if isinstance(merged.get("broadcast"), dict):
        stray.append("broadcast (raíz del agente)")
    channels = merged.get("channels")
    if isinstance(channels, dict) and isinstance(channels.get("broadcast"), dict):
        stray.append("channels.broadcast")

    if stray:
        logger.warning(
            "Agente '%s': bloque de broadcast en un nivel que NADIE lee (%s). El único "
            "path válido es '%s' — tal como está, el transporte no se levanta y el "
            "puerto queda cerrado.",
            agent_id,
            ", ".join(stray),
            _VALID_BROADCAST_PATH,
        )


# ---------------------------------------------------------------------------
# Validación cruzada entre agentes (corre al construir el AgentRegistry)
# ---------------------------------------------------------------------------


def validate_agents(agents: dict[str, AgentConfig]) -> None:
    """Validaciones del canal sobre los agentes regulares, ya mergeados."""
    validate_token_present(agents)
    validate_uniqueness(agents)


def validate_token_present(agents: dict[str, AgentConfig]) -> None:
    """Rechaza un Telegram encendido sin token: el operador pidió un bot que no puede nacer.

    Corre sobre los agentes regulares y no en el modelo: un sub-agente hereda el bloque del
    global y no levanta canales, así que no necesita token.
    """
    missing = sorted(
        agent_id
        for agent_id, cfg in agents.items()
        if (tg_cfg := active_telegram_config(cfg)) is not None and not tg_cfg.token.strip()
    )
    if missing:
        raise ConfigError(
            f"Falta channels.telegram.token en agentes [{', '.join(missing)}]: tienen "
            "'channels.telegram.enabled: true' (propio o heredado de global.yaml). Escribí el "
            "token en agents/main/<id>/config.yaml o apagalo ahí con 'enabled: false'."
        )


def validate_uniqueness(agents: dict[str, AgentConfig]) -> None:
    """
    Rechaza configs donde varios agentes comparten la misma identidad de canal,
    o donde un mismo agente tiene dos canales con el mismo ``broadcast.server.port``.

    Motivo: un bot de Telegram solo admite UN ``getUpdates`` activo por token
    (Telegram API). Si dos agentes declaran el mismo token, el daemon levanta
    pollings que se pisan → errores ``Conflict`` en loop.

    El modelo canónico: un solo agente expone el canal (entry point) y delega
    a los subagentes vía la tool ``delegate``. Los subagentes NO deben
    declarar ``channels.telegram`` apuntando al mismo token que el principal.

    Broadcast port uniqueness: dentro de un mismo agente, dos canales no pueden
    declarar el mismo ``broadcast.server.port`` — ambos intentarían hacer
    ``bind()`` en el mismo puerto del host.
    """
    telegram_tokens: dict[str, list[str]] = {}

    for agent_id, cfg in agents.items():
        tg_cfg = active_telegram_config(cfg)
        if tg_cfg is not None and tg_cfg.token:
            telegram_tokens.setdefault(tg_cfg.token, []).append(agent_id)

        # Unicidad de broadcast.server.port dentro del mismo agente. Solo los
        # servers hacen bind(); un bloque con enabled=false no levanta transporte.
        broadcast_ports: dict[int, list[str]] = {}
        for channel_name, channel_cfg in cfg.channels.items():
            bc = getattr(channel_cfg, "broadcast", None)
            if not cfg.is_channel_active(channel_name):
                continue
            if bc is None or bc.enabled is False or bc.server is None:
                continue
            broadcast_ports.setdefault(bc.server.port, []).append(channel_name)

        duplicated_bc_ports = {p: chs for p, chs in broadcast_ports.items() if len(chs) > 1}
        if duplicated_bc_ports:
            conflicts = "; ".join(
                f"port {p} declarado en [{', '.join(chs)}]"
                for p, chs in duplicated_bc_ports.items()
            )
            raise ConfigError(
                f"Agente '{agent_id}': broadcast.server.port duplicado — {conflicts}. "
                "Cada canal del agente debe usar un puerto de broadcast distinto."
            )

    duplicated_tokens = {tok: ids for tok, ids in telegram_tokens.items() if len(ids) > 1}

    if duplicated_tokens:
        agent_lists = "; ".join(f"agentes [{', '.join(ids)}]" for ids in duplicated_tokens.values())
        raise ConfigError(
            f"Token de Telegram duplicado entre {agent_lists}. "
            "Un token solo admite un polling activo: dejá 'channels.telegram.enabled: true' "
            "únicamente en el agente que actúa como entry point; los subagentes reciben mensajes "
            "vía la tool 'delegate'."
        )


# ---------------------------------------------------------------------------
# Registro del canal
# ---------------------------------------------------------------------------


def register() -> None:
    """Registra la sección ``channels.telegram`` con sus validaciones."""
    register_channel(
        "telegram",
        TelegramChannelConfig,
        validate_raw=warn_stray_broadcast,
        validate_agents=validate_agents,
    )
