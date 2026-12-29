"""Raíces del schema: ``AgentConfig`` y ``GlobalConfig``.

Sección del schema de configuración. Solo declaraciones: sin I/O ni carga de YAML.
Importá desde ``inaki.config.schema`` (o ``inaki.config``).
"""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel, Field, ValidationError, field_validator

from inaki.config.channels import registered_channel, registered_channels
from inaki.config.schema._base import _ConfigBaseModel
from inaki.config.schema.admin import AdminConfig
from inaki.config.schema.app import AppConfig
from inaki.config.schema.channels import ChannelsGlobalConfig
from inaki.config.schema.chat_history import ChatHistoryConfig
from inaki.config.schema.delegation import AgentDelegationConfig, DelegationConfig
from inaki.config.schema.embedding import EmbeddingConfig
from inaki.config.schema.backup import BackupConfig
from inaki.config.schema.identity import IdentityConfig
from inaki.config.schema.knowledge import KnowledgeConfig
from inaki.config.schema.llm import LLMConfig
from inaki.config.schema.memories import MemoriesConfig
from inaki.config.schema.photos import AgentPhotosConfig, PhotosConfig
from inaki.config.schema.providers import ProviderConfig
from inaki.config.schema.scheduler import SchedulerConfig
from inaki.config.schema.skills import SkillsConfig
from inaki.config.schema.tools import SemanticRoutingConfig, ToolsConfig
from inaki.config.schema.transcription import TranscriptionConfig
from inaki.config.schema.user import UserConfig
from inaki.config.schema.workspace import WorkspaceConfig

_ChannelModel = TypeVar("_ChannelModel", bound=BaseModel)


# ---------------------------------------------------------------------------
# AgentConfig — config completa y resuelta para un agente
# ---------------------------------------------------------------------------


class AgentConfig(_ConfigBaseModel):
    """Config completa y RESUELTA de un agente — el resultado del merge, no un fichero.

    Lo que el operador escribe en ``agents/main/<id>/config.yaml`` es un DELTA: cada bloque
    que declara pisa campo a campo al homónimo de ``global.yaml``, y lo que no
    menciona se hereda. Este modelo es lo que queda después de ese merge, y es lo
    único que ve el ensamblador al construir el agente.

    ``id``, ``name`` y ``description`` son exclusivos del agente: no tienen contraparte
    global de la que heredar. En los ficheros, ``id`` es el nombre de la carpeta, ``name``
    es opcional (por defecto, el id) y ``description`` solo es obligatoria en un sub-agente.

    Acá viven únicamente los recursos del tier PER-AGENTE (``llm``, ``embedding``,
    ``memories``, ``chat_history``, ``channels``). Los harness-global
    (``scheduler``, ``knowledge``) no tienen campo en este modelo a propósito:
    declararlos en el YAML de un agente es un error de clave, no un override
    silencioso. ``photos`` es mixto: su campo acá es una VISTA parcial
    (``AgentPhotosConfig``, solo ``scene``) y lo demás del bloque es del arnés.

    Los use cases NO reciben este objeto: el composition root lo traduce a Settings
    VOs (``inaki/kernel/domain/agent_settings.py``) para que el dominio no
    dependa del schema de infraestructura.
    """

    id: str = Field(json_schema_extra={"fijo_en_runtime": True})
    """Identificador técnico del agente: es el nombre de su carpeta.

    Sale de la carpeta (``agents/main/general/`` → ``general``) y no se escribe en
    ningún fichero. Es el que viaja como ``agent_id`` a todo el runtime: scoping
    del historial y la memoria, ``created_by`` de las tareas del scheduler y target
    de las delegaciones. Renombrar la carpeta es cambiar de agente: los datos
    guardados bajo el id viejo dejan de verse.

    No se cambia en runtime con ``config set``: una identidad que cambia a mitad
    de la vida del proceso deja la delegación y los datos apuntando a otro agente."""

    name: str
    """Nombre visible del agente, para humanos.

    Va al prompt del propio agente (así sabe cómo se llama) y aparece junto al id
    en el bloque de descubrimiento de los agentes que pueden delegarle."""

    description: str
    """Qué hace el agente y en qué se especializa — en una frase.

    NO es un comentario: se INYECTA en el system prompt de los OTROS agentes, en
    el bloque «Available agents for delegation», y es lo único que el caller lee
    para decidir a quién delegarle una tarea. Una descripción vaga produce
    delegaciones al agente equivocado. Se colapsa a una sola línea, así que un
    bloque multilínea (``|``) igual termina plano."""

    system_prompt: str = Field(default="", json_schema_extra={"fijo_en_runtime": True})
    """Prompt de sistema del agente. Opcional: si se omite, los sub-agentes de
    memoria (extractor/reconciliador) heredan el prompt hardcodeado por defecto
    del use case correspondiente. Un agente regular sin prompt corre con base
    vacía (responde sin instrucciones de sistema).

    No se cambia en runtime con ``config set``: una inyección de prompt lograda en
    un turno quedaría activa hasta el próximo ``/reload``."""
    llm: LLMConfig
    """Modelo conversacional de este agente. Hereda del ``llm`` global campo a campo."""

    embedding: EmbeddingConfig = Field(json_schema_extra={"fijo_en_runtime": True})
    """Vectorizador de este agente (routing, memoria, knowledge). Hereda del global campo a campo.

    No se cambia en runtime con ``config set``: cambiar el modelo obliga a recrear
    la DB de memoria (la dimensión de los vectores es parte de su esquema)."""

    memories: MemoriesConfig
    """Memoria a largo plazo de este agente: store, digest y los dos jobs nocturnos.

    Recurso per-agente: acá viven los flags ``enabled`` de consolidación y
    reconciliación, que SOLO tienen efecto declarados en el agente."""

    chat_history: ChatHistoryConfig
    """Historial de conversación a corto plazo de este agente y su ventana hacia el LLM."""

    skills: SkillsConfig = SkillsConfig()
    """Selección RAG de las skills de este agente. Hereda del bloque global campo a campo."""

    tools: ToolsConfig = ToolsConfig()
    """Selección y ejecución de tools de este agente.

    Además de heredar el bloque global, es donde un SUB-agente declara
    ``tools.allowed`` para restringir qué tools del caller puede usar."""

    semantic_routing: SemanticRoutingConfig = SemanticRoutingConfig()
    """Políticas de routing comunes a skills y tools de este agente."""

    workspace: WorkspaceConfig = WorkspaceConfig()
    """Sandbox de filesystem de este agente. Un ``path`` propio lo aísla de los demás."""

    delegation: AgentDelegationConfig = AgentDelegationConfig()
    """Si este agente puede delegar, a qué sub-agentes y con qué presupuesto.

    ``enabled`` y ``allowed_targets`` son opt-in per-agente. Los presupuestos
    (``max_iterations_per_sub``, ``timeout_seconds``) heredan el default de
    ``GlobalConfig.delegation`` y se pisan acá. En un sub-agente declarar los
    presupuestos es error: manda siempre el del caller."""

    photos: AgentPhotosConfig | None = None
    """La parte per-agente del pipeline de fotos: hoy, la descripción de escena.

    ``None`` cuando ni el global ni el agente declaran ``photos`` (feature apagada).
    Pisa campo a campo ``photos.scene`` del global. ``photos.faces``,
    ``photos.dedup`` y ``photos.enabled`` son del arnés: declararlos acá aborta la
    carga nombrando el campo."""

    transcription: TranscriptionConfig | None = None
    """Transcripción de audio de este agente. ``None`` → hereda el global.

    Pisa campo a campo el bloque global: ``transcription: {enabled: true}`` la enciende
    en este agente y hereda el provider del global. Sin bloque en ninguno de los dos
    niveles, o sin ``enabled: true``, el agente no transcribe."""

    channels: dict[str, Any] = Field(default={}, json_schema_extra={"fijo_en_runtime": True})
    """Adapters de canal del agente, indexados por su clave en ``channels:``.

    Los bloques de los canales REGISTRADOS (``inaki.config.channels``) llegan acá
    **ya validados y coercionados a su modelo Pydantic** por ``_validate_channels``.
    Para acceso tipado usá ``channel(nombre, Modelo)``; el dict directo sirve para
    iterar los bloques. Que un bloque exista no significa que el canal esté activo:
    puede venir de ``global.yaml`` solo con defaults. Lo está si su ``enabled`` es
    ``true`` tras el merge, y eso lo responde ``is_channel_active(nombre)``.

    No se cambia en runtime con ``config set``: acá viven el token y
    los chats permitidos, y cambiarlos desde un chat sería escalar privilegios.
    """
    providers: dict[str, ProviderConfig] = Field(
        default={}, json_schema_extra={"fijo_en_runtime": True}
    )
    """Registry de proveedores post-merge. Heredado del global + overrides del agente.

    No se cambia en runtime con ``config set``: un ``base_url`` pisado mandaría la
    ``api_key`` a otro host."""

    @field_validator("channels", mode="before")
    @classmethod
    def _validate_channels(cls, value: Any) -> Any:
        """Valida cada bloque de canal contra el modelo que registró su canal.

        Es la ÚNICA puerta de validación de canales, y por eso vive acá y no en
        el loader: cubre por igual los cuatro caminos que construyen un
        ``AgentConfig`` (``load_agent_config``, el builder efímero del flujo
        delegate, el admin server y los tests). Antes ``channels`` era un
        ``dict[str, dict[str, Any]]`` opaco y sus 26 campos —el 14% del schema—
        no se validaban NUNCA al cargar: un typo o un tipo mal puesto viajaba
        hasta el primer uso en runtime, o se comía un default silencioso.

        Un canal desconocido es un error, no un bloque inerte: pasa lo mismo
        que con un typo de campo, el operador escribió algo que nadie lee.
        """
        if not isinstance(value, dict):
            return value

        result: dict[str, Any] = {}
        for name, block in value.items():
            registered = registered_channel(name)
            if registered is None:
                known = ", ".join(registered_channels()) or "(ninguno registrado)"
                raise ValueError(
                    f"channels.{name}: canal desconocido. Canales soportados: {known}."
                )
            schema = registered.model
            if isinstance(block, schema):
                result[name] = block
                continue
            if block is None:
                block = {}
            if not isinstance(block, dict):
                raise ValueError(
                    f"channels.{name}: se esperaba un bloque de config (mapa), "
                    f"recibido {type(block).__name__}."
                )
            try:
                result[name] = schema.model_validate(block)
            except ValidationError as exc:
                raise ValueError(f"channels.{name}: {exc}") from exc
        return result

    def channel(self, name: str, model: type[_ChannelModel]) -> _ChannelModel | None:
        """Bloque ``channels.<nombre>`` tipado como ``modelo``, o ``None`` si no lo declara.

        El schema raíz no tiene un campo por canal: los canales se registran desde
        fuera (``inaki.config.channels``) y cada uno expone su accesor
        (``inaki.channels.telegram.config.telegram_config``) sobre este método.
        """
        block = self.channels.get(name)
        return block if isinstance(block, model) else None

    def is_channel_active(self, name: str) -> bool:
        """``True`` solo si ``channels.<nombre>.enabled`` es ``true`` tras el merge.

        Es el ÚNICO criterio de activación: que el bloque exista no enciende nada (puede
        venir del global solo con defaults). Un canal cuyo modelo no tiene ``enabled``
        (``cli``) no es activable.
        """
        return getattr(self.channels.get(name), "enabled", False) is True

    def active_channel(self, name: str, model: type[_ChannelModel]) -> _ChannelModel | None:
        """Como ``channel``, pero ``None`` también si el canal está apagado."""
        return self.channel(name, model) if self.is_channel_active(name) else None


class GlobalConfig(_ConfigBaseModel):
    """Config del sistema (``config/global.yaml``) — sin agentes.

    Cumple dos roles que conviene no confundir:

    1. **Base del merge**: los bloques que también existen en ``AgentConfig``
       (``llm``, ``embedding``, ``memories``, ``chat_history``, ``skills``,
       ``tools``, ``semantic_routing``, ``workspace``, ``transcription``,
       ``delegation``) son DEFAULTS — cada agente los hereda y pisa solo los
       campos que declara.
    2. **Config exclusivamente global**: ``app``, ``scheduler``, ``knowledge``,
       ``identity``, ``backup``, ``photos``, ``admin``, ``user``, ``channels``, ``listeners`` y ``providers`` no tienen
       contraparte per-agente. Son recursos del arnés o políticas del proceso;
       escribirlos en ``agents/main/<id>/config.yaml`` no los override — según el caso se
       rechaza como clave desconocida o se filtra.

    Las credenciales viven en este mismo fichero (registry ``providers``,
    ``admin.auth_key``), que se crea con permisos 600 y NUNCA se commitea. La
    marca ``secret`` del schema sirve para redactar el campo al mostrarlo
    (``inaki config show``), no para separarlo en otro archivo.
    """

    app: AppConfig
    """Arranque del proceso: logging, agente por defecto y extensiones. Sin override per-agente."""

    llm: LLMConfig
    """Modelo conversacional por DEFECTO. Cada agente lo hereda y lo pisa campo a campo."""

    embedding: EmbeddingConfig = Field(json_schema_extra={"fijo_en_runtime": True})
    """Vectorizador por DEFECTO para routing, memoria y knowledge. Heredable por agente.

    No se cambia en runtime con ``config set``: cambiar el modelo obliga a recrear
    la DB de memoria (la dimensión de los vectores es parte de su esquema)."""

    memories: MemoriesConfig
    """Defaults de la memoria a largo plazo: store, digest y los dos jobs nocturnos.

    Los flags ``enabled`` de consolidación y reconciliación son PER-AGENTE:
    declararlos acá no enciende nada, van en ``agents/main/<id>/config.yaml``."""

    chat_history: ChatHistoryConfig
    """Defaults del historial de conversación a corto plazo. Heredable por agente."""

    channels: ChannelsGlobalConfig = Field(
        default=ChannelsGlobalConfig(), json_schema_extra={"fijo_en_runtime": True}
    )
    """Flags de presentación transversales a todos los canales. Solo global.

    En el mismo bloque del YAML se pueden escribir defaults por canal
    (``channels.telegram``, ``channels.gateway``…): esos sí los hereda cada agente.

    No se cambia en runtime con ``config set``: es la misma superficie de canales
    que el bloque del agente, y esa decide quién puede hablarle al bot."""
    skills: SkillsConfig = SkillsConfig()
    """Defaults de la selección RAG de skills. Heredable por agente."""

    tools: ToolsConfig = ToolsConfig()
    """Defaults de selección y ejecución de tools. Heredable por agente."""

    semantic_routing: SemanticRoutingConfig = SemanticRoutingConfig()
    """Defaults de las políticas de routing comunes a skills y tools. Heredable por agente."""

    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    """Motor de tareas programadas. Recurso HARNESS-GLOBAL: una sola instancia, sin per-agente.

    Solo corre bajo ``inaki daemon``. Para aislar agendas hay que levantar otra
    instancia del arnés con su propio ``--home`` / ``INAKI_HOME``."""

    # default_factory (no `= SchedulerConfig()`): los campos RuntimePath se resuelven
    # contra `get_inaki_home()` en CADA instanciación de GlobalConfig (runtime, ya con el
    # home seteado), no al importar el módulo. Sin esto, `--home` no relocaliza la db si
    # el bloque `scheduler` falta del YAML. Vale para todo config con RuntimePath usado
    # como default de GlobalConfig/AgentConfig.
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    """Identidad de usuario: TTL de los tokens de registro y límite de canjes fallidos.

    Recurso HARNESS-GLOBAL: una sola ``identity.db`` para todos los agentes. Bloque
    nuevo con defaults: una instalación que no lo declara sigue arrancando igual."""

    backup: BackupConfig = BackupConfig()
    """Copias de seguridad de la instancia: cuántos días se conserva cada una.

    Recurso HARNESS-GLOBAL, sin per-agente. Bloque nuevo con defaults: una instalación
    que no lo declara conserva cada copia 7 días."""

    workspace: WorkspaceConfig = WorkspaceConfig()
    """Sandbox de filesystem por DEFECTO para las tools. Heredable por agente."""

    delegation: DelegationConfig = DelegationConfig()
    """Presupuestos por DEFECTO de una llamada delegada: iteraciones y timeout.

    Cada agente los hereda y los pisa en su ``AgentConfig.delegation``. QUIÉN
    puede delegar y a quién (``enabled``, ``allowed_targets``) se decide solo
    per-agente: acá no se aceptan."""

    admin: AdminConfig = Field(default=AdminConfig(), json_schema_extra={"fijo_en_runtime": True})
    """Admin server HTTP del daemon: dónde escucha y con qué clave se protege.

    Es la puerta por la que la CLI habla con el daemon y por la que se expone el
    endpoint de invocación admin ``POST /admin/tool/invoke``.

    No se cambia en runtime con ``config set``: de su host y su puerto depende que
    la CLI siga alcanzando al daemon, y ``auth_key`` es una credencial."""

    user: UserConfig = UserConfig()
    """Preferencias del dueño de la instancia (hoy: la timezone del cron y los timestamps)."""

    transcription: TranscriptionConfig | None = None
    """Transcripción de audio por DEFECTO. ``None`` = sin transcripción global.

    Un agente puede declarar el suyo y pisarlo campo a campo (p. ej. solo
    ``enabled: true``)."""

    knowledge: KnowledgeConfig = Field(
        default_factory=KnowledgeConfig
    )  # default_factory: ver nota en `scheduler` (RuntimePath en T7)
    """Pipeline de RAG sobre fuentes externas (documentos, SQLite) y sus índices.

    Recurso HARNESS-GLOBAL: se declara SOLO acá — no existe ``knowledge`` en
    ``AgentConfig``, así que todos los agentes comparten el mismo corpus y los
    mismos umbrales. Para aislar corpus hay que levantar otra instancia del arnés
    con su propio ``--home`` / ``INAKI_HOME``."""

    photos: PhotosConfig | None = None
    """Configuración del pipeline de fotos. None = feature desactivada (no se carga nada)."""
    providers: dict[str, ProviderConfig] = Field(
        default={}, json_schema_extra={"fijo_en_runtime": True}
    )
    """Registry top-level de proveedores — credenciales compartidas por vendor.

    No se cambia en runtime con ``config set``: un ``base_url`` pisado mandaría la
    ``api_key`` a otro host."""

    listeners: dict[str, Any] = Field(default={}, json_schema_extra={"fijo_en_runtime": True})
    """Canales que ESCUCHAN en el proceso (un listener propio), indexados por nombre de canal.

    Recurso HARNESS-GLOBAL: un listener por proceso, no por agente, así que su config
    vive solo acá y un ``listeners:`` en ``agents/main/<id>/config.yaml`` aborta la carga. Cada
    clave debe ser un canal registrado QUE declare un modelo global
    (``register_channel(..., global_model=)``); el bloque llega **ya validado y
    coercionado a ese modelo**. Un nombre desconocido, o de un canal sin modelo
    global, aborta la carga nombrando los válidos. Para acceso tipado usá
    ``listener(nombre, Modelo)``.

    No se cambia en runtime con ``config set``: acá viven el puerto y las credenciales
    de la superficie expuesta, y cambiarlos desde un chat sería escalar privilegios."""

    @field_validator("listeners", mode="before")
    @classmethod
    def _validate_listeners(cls, value: Any) -> Any:
        """Valida cada bloque de ``listeners`` contra el ``global_model`` de su canal.

        Misma forma que ``AgentConfig._validate_channels``, y por la misma razón es la
        única puerta: cubre el loader, el admin server y los tests. El módulo config
        no conoce ningún canal; lo que sabe lo trae el registro.
        """
        if not isinstance(value, dict):
            return value

        result: dict[str, Any] = {}
        for name, block in value.items():
            registered = registered_channel(name)
            schema = registered.global_model if registered is not None else None
            if schema is None:
                valid = ", ".join(
                    n for n, c in registered_channels().items() if c.global_model is not None
                )
                raise ValueError(
                    f"listeners.{name}: no es un canal con listener. "
                    f"Listeners soportados: {valid or '(ninguno registrado)'}."
                )
            if isinstance(block, schema):
                result[name] = block
                continue
            if block is None:
                block = {}
            if not isinstance(block, dict):
                raise ValueError(
                    f"listeners.{name}: se esperaba un bloque de config (mapa), "
                    f"recibido {type(block).__name__}."
                )
            try:
                result[name] = schema.model_validate(block)
            except ValidationError as exc:
                raise ValueError(f"listeners.{name}: {exc}") from exc
        return result

    def listener(self, name: str, model: type[_ChannelModel]) -> _ChannelModel | None:
        """Bloque ``listeners.<nombre>`` tipado como ``modelo``, o ``None`` si no lo declara.

        Gemelo de ``AgentConfig.canal``: cada canal con listener expone su accesor
        sobre este método.
        """
        block = self.listeners.get(name)
        return block if isinstance(block, model) else None
