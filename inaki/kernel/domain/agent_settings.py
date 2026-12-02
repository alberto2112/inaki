"""Settings per-use-case — el vocabulario de configuración que el dominio posee.

Cada use case del kernel declara acá EXACTAMENTE los parámetros que consume,
en lugar de recibir el ``AgentConfig`` completo de ``inaki/config``. La
dirección de dependencia queda legal: el composition root (``inaki/app/settings.py``)
es el ÚNICO lugar que mapea config (YAML mergeado) → estos VOs.

Beneficio colateral: los tests unitarios construyen el VO con solo los campos
que les importan — sin armar un ``AgentConfig`` completo con providers,
embedding y credenciales irrelevantes para pasar la validación.

Los defaults espejan los del schema (``inaki/config/schema``, fuente user-facing).
En runtime no hay riesgo de drift: el container siempre pasa valores explícitos
leídos de la config — los defaults de acá solo alivianan la construcción en tests.

## Por qué algunos nombres NO coinciden con los del schema

Los renombrados del mapeo son deliberados, no accidentes. Los dos patrones:

1. **Aplanado con prefijo de namespace.** El schema anida
   (``skills.semantic_routing_top_k``); estos VOs son planos de un solo nivel,
   así que el bloque de origen sobrevive como prefijo: ``skills_top_k`` y
   ``tools_top_k``. Sin el prefijo, dos campos homónimos de bloques distintos
   colisionarían en el mismo VO.
2. **El VO nombra mejor que el schema.** ``memories.digest_filename`` no es un
   nombre de fichero: es un TEMPLATE con placeholders ``{channel}`` y
   ``{chat_id}``, y por eso acá se llama ``digest_template``. Alinear el VO
   sería perder precisión; alinear el schema sería un breaking change en la
   config del usuario (desde ``config-falla-ruidoso``, una clave desconocida
   aborta el arranque, así que renombrar un campo del schema exige migración).

La tabla completa del mapeo vive donde se ejecuta: los builders
``build_*_settings`` de ``inaki/app/settings.py`` y de los ``wiring.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel

# Fallback del sistema para ``keep_last_messages`` cuando la config trae el
# sentinel 0. Vivía en infrastructure/config.py; se muda con la lógica que
# lo consume (``MemorySettings.resolved_keep_last_messages``).
KEEP_LAST_MESSAGES_FALLBACK = 84

_DIGEST_SCOPE_SANITIZER = re.compile(r"[^a-zA-Z0-9_-]")


def sanitize_digest_scope(value: str | None) -> str:
    """
    Normaliza un valor de ``channel`` o ``chat_id`` para usarlo como segmento
    de un nombre de archivo del digest.

    - ``None`` o cadena vacía → ``"default"``.
    - Cualquier carácter fuera de ``[a-zA-Z0-9_-]`` se reemplaza por ``_``
      (cubre IDs negativos de Telegram, dos puntos, espacios, etc.).
    """
    if not value:
        return "default"
    sanitized = _DIGEST_SCOPE_SANITIZER.sub("_", value)
    return sanitized or "default"


class ConsolidationSettings(BaseModel, frozen=True):
    """Parámetros que ``ConsolidateMemoryUseCase`` consume del job de consolidación."""

    min_relevance_score: float = 0.5
    keep_last_messages: int = 0
    channels_infused: tuple[str, ...] | None = None

    def resolved_keep_last_messages(self) -> int:
        """
        Devuelve cuántos mensajes preservar por agente tras la consolidación.
        0 (default) es un sentinel que significa 'usar el fallback del sistema'.
        Cualquier valor > 0 se respeta tal cual.
        """
        if self.keep_last_messages <= 0:
            return KEEP_LAST_MESSAGES_FALLBACK
        return self.keep_last_messages


class ReconciliationSettings(BaseModel, frozen=True):
    """Parámetros que ``ReconcileMemoryUseCase`` consume del job de reconciliación."""

    similarity_threshold: float = 0.80
    top_k: int = 10


class CaptureSettings(BaseModel, frozen=True):
    """Parámetros que la tool ``memory`` consume de la captura de recuerdos en vivo."""

    enabled: bool = True
    dedup_similarity: float = 0.80


class MemorySettings(BaseModel, frozen=True):
    """Parámetros de memoria que consumen ``ConsolidateMemoryUseCase``,
    ``ReconcileMemoryUseCase`` y ``RunAgentUseCase``.

    Estructura espejo del YAML ``memories``: campos de digest COMPARTIDOS en la
    raíz, y tres sub-VOs hermanos (``consolidation`` / ``reconciliation`` /
    ``capture``) con los parámetros propios de cada job.

    ``digest_template`` llega ya resuelto a ruta absoluta por el container
    (la expansión de ``~/.inaki/`` es responsabilidad del loader de config).
    Admite los placeholders ``{agent_id}``, ``{channel}`` y ``{chat_id}``.
    """

    digest_template: str = "mem/digest_{agent_id}_{channel}_{chat_id}.md"
    digest_size: int = 14
    consolidation: ConsolidationSettings = ConsolidationSettings()
    reconciliation: ReconciliationSettings = ReconciliationSettings()
    capture: CaptureSettings = CaptureSettings()

    def resolved_digest_path(
        self, agent_id: str | None, channel: str | None, chat_id: str | None
    ) -> Path:
        """
        Devuelve la ruta del digest markdown del agente ``agent_id`` para el scope
        ``(channel, chat_id)``.

        Aplica ``sanitize_digest_scope`` a los tres componentes y formatea el
        template. Los agentes comparten un mismo fichero de memoria y un mismo
        template global: sin ``{agent_id}`` dos agentes con el mismo scope se
        pisan el digest. Si el template no contiene los placeholders (config
        propia del operador), se devuelve la misma ruta para todos los scopes.
        """
        aid = sanitize_digest_scope(agent_id)
        ch = sanitize_digest_scope(channel)
        cid = sanitize_digest_scope(chat_id)
        formatted = self.digest_template.format(agent_id=aid, channel=ch, chat_id=cid)
        return Path(formatted)


class RunAgentSettings(BaseModel, frozen=True):
    """Parámetros que ``RunAgentUseCase`` consume — y nada más.

    ``workspace_root`` y ``users_dir`` llegan pre-resueltos a ruta absoluta por el
    container (``users_dir`` = ``<home>/users``, reanclado por ``--home``/``INAKI_HOME``).
    ``timestamp_channels`` generaliza el flag ``channels.telegram.add_llm_timestamp``:
    el use case antepone timestamps cuando el canal del turno está en el set.
    """

    agent_id: str
    name: str = ""
    description: str = ""
    system_prompt: str = ""
    workspace_root: str = ""
    users_dir: str = ""
    # Base para resolver ``@include(<archivo>)`` relativos del prompt: el home de
    # instancia (``~/.inaki/``), reanclado por ``--home``/``INAKI_HOME``. Llega
    # pre-resuelto por el container. Vacío → los includes relativos resuelven contra cwd.
    include_base_dir: str = ""
    merge_chats: bool = False
    # Ventana del historial en mensajes CONVERSACIONALES (``chat_history.max_messages``).
    # La aplica ``SQLiteHistoryStore.load`` en SQL; el turno inyectado la aplica en
    # memoria sobre el historial que manda el cliente. ``0`` = sin límite.
    historial_max_mensajes: int = 0
    min_words_threshold: int = 0
    skills_min_skills: int = 10
    skills_top_k: int = 3
    skills_min_score: float = 0.0
    skills_sticky_ttl: int = 3
    tools_min_tools: int = 10
    tools_top_k: int = 5
    tools_min_score: float = 0.0
    tools_sticky_ttl: int = 3
    # Tools siempre visibles: sus schemas se unionan al resultado del routing sin
    # contar contra top_k. Para tools de orquestación que el LLM selecciona por
    # razonamiento (delegate) — deben estar VISIBLES para poder ser razonadas.
    tools_pinned: frozenset[str] = frozenset({"delegate"})
    tool_call_max_iterations: int = 5
    circuit_breaker_threshold: int = 2
    request_delay_seconds: float = 2.0
    timestamp_channels: frozenset[str] = frozenset()
    # Persistencia del rastro de tool calls (par assistant+tool_calls ↔ tool_results)
    # en el historial. Default True (memoria episódica de las propias acciones).
    # Solo el agente principal; ver ``persist-tool-calls`` en CLAUDE.md.
    persist_tool_calls: bool = True
    persist_tool_result_max_chars: int = 2000
    memory: MemorySettings = MemorySettings()
    user_timezone: str | None = None
    """Zona IANA del usuario (``user.timezone``) para las variables de fecha y hora
    del system prompt. ``None`` → zona local del sistema (tests que construyen el VO
    a mano); en runtime el composition root SIEMPRE la pasa."""


class OneShotSettings(BaseModel, frozen=True):
    """Parámetros que ``RunAgentOneShotUseCase`` consume."""

    agent_id: str
    system_prompt: str = ""
    circuit_breaker_threshold: int = 2
    request_delay_seconds: float = 2.0
    allowed_tools: frozenset[str] | None = None
    """Allow-list de nombres de tools. ``None`` = sin restricción (toolkit completo, menos
    ``delegate``). Si trae nombres, el OneShot expone SOLO esas (intersección con el registry
    recibido). La pobla el builder efímero del flujo delegate desde ``tools.allowed`` del
    sub-agente; un nombre que no exista en el registry se ignora."""
