"""
ConsolidateMemoryUseCase — extrae recuerdos del historial y lo trunca.

Flujo:
  1. Cargar los lotes pendientes (`infused = 0`) agrupados por IDENTIDAD
     (`IHistoryStore.load_uninfused_by_identity`): la identidad guardada de la
     conversación o, si no hay, la propia conversación ``(channel, chat_id)``.
  2. Si no hay pendientes → no-op idempotente (sin trim, sin nada)
  3. Cada lote es un grupo distinto: el LLM extractor no mezcla contextos no
     relacionados (p. ej. dos grupos de Telegram del mismo agente), pero sí une
     las conversaciones de un mismo usuario (``("user", slug)``).
  4. Por cada lote:
       a. Enviar los mensajes del lote al LLM con prompt extractor
       b. Filtrar hechos por min_relevance_score
       c. Para cada hecho: generar embedding + construir MemoryEntry
          (con el ``channel``/``chat_id`` de la IDENTIDAD del lote) + persistir
       d. Regenerar digest markdown de la identidad — vía ``DigestWriter``
          (`inaki/memory/use_cases/digest.py`), compartido con la tool `memory`
       e. Marcar como ``infused=1`` las filas del lote POR ID — DENTRO del loop,
          justo después de procesarlo. Por id y no por scope: un lote cruza
          conversaciones, y un mensaje que entra durante la extracción no está en
          los ids leídos, así que queda pendiente en vez de perderse. Si un lote
          posterior falla, los ya procesados quedan marcados y no se reprocesan.
       f. Esperar ``delay_seconds`` antes del siguiente lote
          (excepto el último) para no saturar el LLM remoto.
  5. `history.trim(agent_id, keep_last=resolved_keep_last)` — solo
     si TODOS los lotes tuvieron éxito (llegamos hasta aquí).

Si falla la extracción/persistencia de UN lote, abortamos: los anteriores
ya quedaron marcados (infused=1) y sus recuerdos en la DB; el fallido y los
siguientes conservan infused=0 y se reintentarán en la próxima corrida.
El trim NO corre si hay un fallo — el historial de los no marcados queda intacto.
Para evitar duplicados a largo plazo, los embeddings idénticos (mismo
``content``) se reemplazan por id en el adaptador SQLite.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel._json_extract import extract_json_array
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.memory.policy import MEMORY_POLICY
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.errors import ConsolidationError
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

# Instrucciones del extractor (default canónico). Se usa tal cual como
# system_prompt del sub-agente cuando éste no declara uno propio, y también en
# modo directo (LLM sin sub-agente) concatenando la conversación al final.
# NO lleva placeholders: el historial se concatena aparte (modo directo) o
# viaja como `task` (modo sub-agente). Por eso las llaves del JSON van simples.
#
# El bloque SAVE/NEVER/formato de contenido vive en ``inaki.memory.policy``
# (``MEMORY_POLICY``) — única fuente de verdad, compartida con la ``description``
# de la operación ``create`` de la tool ``memory``. El texto RESULTANTE de esta
# composición es idéntico al que tenía esta constante antes de extraer la
# política (ver ``tests/memory/test_policy.py``).
_EXTRACTOR_INSTRUCTIONS = (
    """\
## Instructions

You are a long-term memory extractor for a personal AI assistant.
"""
    + MEMORY_POLICY
    + """
**The `relevance` field encodes your confidence that this memory is worth keeping**:
- Close to 1.0 → you are certain this is important and should be preserved
- Close to 0.0 → you are unsure, it might be noise
- Only include memories you feel confident about. If you are genuinely unsure, omit the entry entirely rather than assigning a low relevance score.

If the conversation shows facts that were ALREADY saved through the `memory` tool (visible as `memory` tool calls with `operation: "create"` and their results), do NOT extract those again — they are already in long-term memory. Only extract what was not captured live.

Return ONLY valid JSON with the following schema, no additional text:
[
  {
    "content": "contextually rich description of the fact, preference, or event",
    "relevance": 0.0-1.0,
    "tags": ["tag1", "tag2"],
    "timestamp": "2026-04-09T15:30:00Z"
  }
]

The "timestamp" field is optional. If included, use the timestamp of the most relevant message (ISO8601 UTC).
If there is NOTHING worth remembering long-term, return an empty array: []
"""
)


@dataclass
class ConsolidationResult:
    memories_extracted: int
    kept_messages: int


class ConsolidateMemoryUseCase:
    def __init__(
        self,
        llm: ILLMProvider,
        memory: IMemoryRepository,
        embedder: IEmbeddingProvider,
        history: IHistoryStore,
        agent_id: str,
        memory_config: MemorySettings,
        delay_seconds: int = 0,
        digest: DigestWriter | None = None,
    ) -> None:
        self._llm = llm
        self._memory = memory
        self._embedder = embedder
        self._history = history
        self._agent_id = agent_id
        self._memory_cfg = memory_config
        # Espera entre extracciones de scopes ``(channel, chat_id)`` distintos
        # dentro del mismo agente. Misma intención que el delay entre agentes
        # del ``ConsolidateAllAgentsUseCase``: respetar rate limits del LLM remoto.
        self._delay_seconds = max(0, int(delay_seconds))
        # Escritor del digest markdown — compartido con la tool `memory` (create
        # en vivo). Si no se inyecta uno (wiring futuro), se construye acá mismo
        # para no romper ninguna construcción existente del use case.
        self._digest = digest or DigestWriter(memory, agent_id=agent_id, settings=memory_config)

        # Extractor sub-agente — wired post-construcción por el ensamblador (pasada 3)
        # cuando memory.llm.agent_id apunta a un sub-agente válido. Si está
        # seteado, execute() delega la extracción al sub-agente vía one-shot.
        # Si es None, usa el prompt hardcodeado + self._llm como antes.
        self._extractor_one_shot: RunAgentOneShotUseCase | None = None
        self._extractor_max_iterations: int = 5
        self._extractor_timeout_seconds: int = 180
        # System prompt override del sub-agente. None = el sub-agente no declaró
        # uno propio → se usa _EXTRACTOR_INSTRUCTIONS (default canónico). El
        # container lo resuelve desde el YAML del sub-agente al wirear.
        self._extractor_system_prompt: str | None = None

    def set_extractor(
        self,
        one_shot: RunAgentOneShotUseCase,
        *,
        system_prompt_override: str | None = None,
        max_iterations: int = 5,
        timeout_seconds: int = 180,
    ) -> None:
        """Configura un sub-agente extractor.

        ``system_prompt_override``: si el sub-agente declara un ``system_prompt``
        propio en su YAML, se pasa acá y SOBREESCRIBE las ``_EXTRACTOR_INSTRUCTIONS``
        hardcodeadas. Si es None (campo omitido en el YAML), el sub-agente corre
        con las instrucciones por defecto — única fuente de verdad, sin duplicación.
        """
        self._extractor_one_shot = one_shot
        self._extractor_system_prompt = system_prompt_override
        self._extractor_max_iterations = max_iterations
        self._extractor_timeout_seconds = timeout_seconds

    def _channels_infused(self) -> list[str] | None:
        # tuple inmutable del VO → list para el contrato del port de history.
        cfg_channels = self._memory_cfg.consolidation.channels_infused
        return list(cfg_channels) if cfg_channels else None

    async def pending(self, conversation: IdentityScope) -> int:
        """Mensajes de ``conversacion`` que una consolidación aprendería hoy.

        Respeta ``channels_infused``: si el canal no se consolida por config, no hay
        nada que aprender y devuelve 0 (borrar esa conversación no pregunta).
        """
        channels = self._channels_infused()
        if channels is not None and conversation.channel not in channels:
            return 0
        return await self._history.count_uninfused(self._agent_id, conversation)

    async def execute(self, conversation: IdentityScope | None = None) -> str:
        """
        Ejecuta la consolidación completa o la de UNA conversación.
        Retorna un mensaje descriptivo del resultado.
        Lanza ConsolidationError si falla (historial intacto).

        Con ``conversacion`` solo se extrae de sus filas pendientes (con su identidad
        efectiva) y NO se trunca: el trim es global por agente y borra por
        antigüedad, consolidado o no, así que podría llevarse lo pendiente de otras
        conversaciones. Es lo que usa "aprender y borrar" antes de borrar una sesión.
        """
        # 1. Cargar solo los mensajes NO procesados aún por el extractor.
        # Si channels_infused está configurado, se filtran los canales para que
        # la consolidación solo incluya mensajes de esos canales (p. ej. solo
        # "telegram" y no mensajes de CLI o daemon que no aportan recuerdos relevantes).
        # tuple inmutable del VO → list para el contrato del port de history.
        batches = await self._history.load_uninfused_by_identity(
            self._agent_id, channels=self._channels_infused(), conversation=conversation
        )
        if not batches:
            return "No hay mensajes nuevos para consolidar."

        # 2. Cada lote ya viene agrupado por IDENTIDAD efectiva (la guardada de la
        # conversación o, si no hay, la propia conversación), en orden de aparición.
        # Dos conversaciones de un mismo usuario son UN lote y UNA extracción. Se
        # extrae solo de lo conversacional (user/assistant); el rastro `tool` viaja
        # en `ids` para marcarse junto con el resto del lote.
        batches = [
            batch
            for batch in batches
            if any(m.role in (Role.USER, Role.ASSISTANT) for m in batch.messages)
        ]
        if not batches:
            return "No hay mensajes user/assistant para consolidar."

        logger.info(
            "Consolidación '%s': %d mensaje(s) repartidos en %d identidad(es)",
            self._agent_id,
            sum(len(batch.ids) for batch in batches),
            len(batches),
        )

        # 3. Procesar cada lote. Si UNO falla, abortamos sin truncar. Los lotes
        # procesados antes del fallo YA quedaron marcados (infused=1) dentro del
        # loop — no se reprocesan. El lote fallido y los siguientes conservan
        # infused=0 y se reintentarán en la próxima corrida.
        total_stored = 0
        for idx, batch in enumerate(batches):
            identity = batch.identity
            dialogue = [m for m in batch.messages if m.role in (Role.USER, Role.ASSISTANT)]
            stored = await self._consolidate_scope(identity.channel, identity.chat_id, dialogue)
            total_stored += stored

            # Marcar por IDS de fila (no por scope): un lote de identidad cruza
            # varias conversaciones, y un mensaje que entró durante la extracción
            # no está en `lote.ids`, así que queda pendiente. Si falla, abortamos
            # con ConsolidationError — el trim no corre.
            try:
                await self._history.mark_infused_ids(self._agent_id, batch.ids)
            except Exception as exc:
                raise ConsolidationError(
                    f"Error marcando mensajes como infused (identidad={tuple(identity)!r}): {exc}"
                ) from exc

            # Delay entre lotes (no antes del primero, no después del último).
            is_last = idx == len(batches) - 1
            if not is_last and self._delay_seconds > 0:
                logger.debug(
                    "Consolidación '%s': esperando %ds antes del siguiente lote",
                    self._agent_id,
                    self._delay_seconds,
                )
                await asyncio.sleep(self._delay_seconds)

        if conversation is not None:
            logger.info(
                "Consolidación de %r para '%s': %d recuerdo(s) extraído(s), sin truncar",
                tuple(conversation),
                self._agent_id,
                total_stored,
            )
            return f"✓ {total_stored} recuerdo(s) extraído(s) de la conversación."

        # 4. Truncar historial (solo si llegamos hasta aquí sin errores).
        keep_last = self._memory_cfg.consolidation.resolved_keep_last_messages()
        try:
            await self._history.trim(self._agent_id, keep_last=keep_last)
        except Exception as exc:
            raise ConsolidationError(f"Error truncando historial: {exc}") from exc

        logger.info(
            "Consolidación completada para '%s': %d recuerdo(s) extraído(s) "
            "en %d scope(s), últimos %d mensaje(s) preservados",
            self._agent_id,
            total_stored,
            len(batches),
            keep_last,
        )
        return (
            f"✓ {total_stored} recuerdo(s) extraído(s) en {len(batches)} scope(s). "
            f"Historial truncado (últimos {keep_last} mensajes preservados)."
        )

    async def _consolidate_scope(
        self,
        channel: str | None,
        chat_id: str | None,
        scope_messages: list[Message],
    ) -> int:
        """
        Extrae y persiste recuerdos para UN scope ``(channel, chat_id)``.

        Devuelve la cantidad de recuerdos persistidos. Lanza
        ``ConsolidationError`` ante cualquier fallo del LLM o de la
        persistencia — el caller decide si propagar o continuar.
        """

        def _fmt(m: Message) -> str:
            if m.timestamp is not None:
                ts = m.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
                return f"{m.role.value} [{ts}]: {m.content}"
            return f"{m.role.value}: {m.content}"

        history_text = "\n".join(_fmt(m) for m in scope_messages)

        # Extracción: dos caminos. En AMBOS, _EXTRACTOR_INSTRUCTIONS es el default;
        # el sub-agente puede sobreescribirlo declarando su propio system_prompt.
        #  a) Sub-agente extractor configurado → delegar via one-shot. El historial
        #     viaja como `task`; el system_prompt son solo las instrucciones
        #     (override del sub-agente, o el default si no declaró uno).
        #  b) Default → instrucciones + conversación embebida + LLM directo (legacy).
        try:
            if self._extractor_one_shot is not None:
                effective_prompt = self._extractor_system_prompt or _EXTRACTOR_INSTRUCTIONS
                raw_json = await self._extractor_one_shot.execute(
                    task=history_text,
                    system_prompt=effective_prompt,
                    max_iterations=self._extractor_max_iterations,
                    timeout_seconds=self._extractor_timeout_seconds,
                )
            else:
                prompt = f"{_EXTRACTOR_INSTRUCTIONS}\n## Conversation:\n\n{history_text}\n"
                response = await self._llm.complete(
                    messages=[],
                    system_prompt=prompt,
                )
                raw_json = response.text
        except Exception as exc:
            raise ConsolidationError(
                f"El LLM falló durante la extracción "
                f"(channel={channel!r}, chat_id={chat_id!r}): {exc}"
            ) from exc

        logger.debug(
            "Extractor scope=(%r, %r) — respuesta raw (primeros 500 chars): %s",
            channel,
            chat_id,
            raw_json[:500],
        )

        try:
            facts = self._parse_facts(raw_json)
        except ConsolidationError:
            raise
        except Exception as exc:
            raise ConsolidationError(
                f"Error parseando respuesta del LLM "
                f"(channel={channel!r}, chat_id={chat_id!r}): {exc}"
            ) from exc

        if not facts:
            logger.info(
                "Scope (%r, %r): el LLM no encontró recuerdos relevantes",
                channel,
                chat_id,
            )

        # Filtro por relevance mínimo (ahorra tokens de embedding).
        threshold = self._memory_cfg.consolidation.min_relevance_score
        filtered: list[dict] = []
        dropped = 0
        for fact in facts:
            try:
                score = float(fact.get("relevance", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            if score >= threshold:
                filtered.append(fact)
            else:
                dropped += 1
        if dropped:
            logger.info(
                "Scope (%r, %r): %d recuerdo(s) descartado(s) por relevance < %.2f",
                channel,
                chat_id,
                dropped,
                threshold,
            )
        facts = filtered

        # La extracción puede tardar: si mientras tanto la conversación se vinculó a
        # un usuario (reetiquetado), los recuerdos van a la identidad NUEVA. Si no, el
        # reetiquetado ya corrió y estos quedarían varados en el scope viejo, que
        # ningún turno lee. Solo aplica a un lote que todavía es una conversación.
        if channel is not None and chat_id is not None and channel != USER_CHANNEL:
            actual = await self._history.load_identity(self._agent_id, channel, chat_id)
            if actual is not None:
                channel, chat_id = actual.channel, actual.chat_id

        # Embeddings + persistencia.
        stored = 0
        for fact in facts:
            try:
                embedding = await self._embedder.embed_passage(fact["content"])
                created_at = None
                raw_ts = fact.get("timestamp")
                if raw_ts:
                    try:
                        created_at = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        pass
                entry = MemoryEntry(
                    content=fact["content"],
                    embedding=embedding,
                    relevance=float(fact.get("relevance", 0.5)),
                    tags=fact.get("tags", []),
                    agent_id=self._agent_id,
                    channel=channel,
                    chat_id=chat_id,
                    created_at=created_at or datetime.now(timezone.utc),
                )
                await self._memory.store(entry)
                stored += 1
            except Exception as exc:
                # `from None`: una ValidationError o el embedder citan el recuerdo.
                logger.debug("Recuerdo que no se pudo persistir: %r", fact, exc_info=exc)
                raise ConsolidationError(
                    f"Error persistiendo un recuerdo "
                    f"(channel={channel!r}, chat_id={chat_id!r}): {type(exc).__name__}"
                ) from None

        # Regenerar el digest del scope (best-effort, no aborta).
        await self._digest.write(channel, chat_id)

        return stored

    @staticmethod
    def _invalid_json(raw: str) -> ConsolidationError:
        """El error no cita la respuesta: quien lo captura lo loguea con su traceback."""
        logger.debug("Extractor — respuesta sin JSON válido: %s", raw[:300])
        return ConsolidationError(f"El LLM no devolvió JSON válido ({len(raw)} caracteres)")

    def _parse_facts(self, raw: str) -> list[dict]:
        """Extrae y valida el JSON de recuerdos del LLM."""
        raw = raw.strip()

        # El LLM a veces envuelve en markdown ```json ... ```
        if raw.startswith("```"):
            lines = raw.splitlines()
            raw = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
            raw = raw.strip()

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # Fallback: el modelo agregó texto antes/después del array JSON.
            # Extraemos el primer array balanceado y parseamos SOLO eso.
            candidate = extract_json_array(raw)
            if candidate is None:
                raise self._invalid_json(raw)
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError as exc2:
                raise self._invalid_json(raw) from exc2

        if not isinstance(data, list):
            raise ConsolidationError(f"Se esperaba una lista JSON, recibido: {type(data).__name__}")

        validated = []
        for item in data:
            if not isinstance(item, dict) or "content" not in item:
                continue
            validated.append(item)

        return validated
