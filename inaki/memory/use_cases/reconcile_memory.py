"""
ReconcileMemoryUseCase — protocolo de reconciliación de memoria («reflection»).

Objetivo: reconsiderar recuerdos viejos que un recuerdo nuevo vuelve obsoletos
o contradictorios.

Ejemplo canónico: el usuario dijo "estoy enfermo, tomo tratamiento X" (recuerdo
viejo); días después "ya me recuperé, dejé el tratamiento" (recuerdo nuevo).
El protocolo los fusiona en un recuerdo actualizado que preserva la línea
temporal, soft-deleteando los viejos.

Modo: BALANCEADA + SEED-BASED.

Flujo:
  1. Cargar todos los recuerdos no reconciliados del agente (todos los scopes).
  2. Para cada seed (en orden cronológico):
       a. Si el seed ya fue procesado en esta corrida → saltar.
       b. Buscar vecinos por similitud coseno; filtrar al MISMO scope del seed.
       c. Si no hay vecinos sobre el umbral → marcar seed como reconciliado y seguir.
       d. Enviar seed + cluster al LLM para decidir qué hacer.
       e. Aplicar acciones: merge, supersede, downweight, keep.
       f. Marcar como reconciliados todos los ids del cluster que no fueron borrados.
  3. Devolver resumen con contadores.

Vecinos: ``search_with_scores`` filtra por el agente y por el scope del seed
ANTES del corte de ``top_k`` (el fichero de memoria es compartido entre agentes:
un recuerdo ajeno nunca entra al cluster). El filtro de abajo se repite en Python:
cubre el seed "global" (``channel``/``chat_id`` en ``None``, que para la búsqueda
es "sin filtro") y defiende la regla si un repo no la cumple.

Anti-loop: los MemoryEntry nuevos creados por la acción «merge» se persisten con
``reconciled=True``. Así no re-entran al ciclo como seeds en la próxima corrida.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel._json_extract import extract_json_array
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prompt hardcodeado del reconciliador (en inglés — el LLM comprende mejor;
# routing_keywords no aplica acá porque no es una tool del LLM).
# ---------------------------------------------------------------------------

_RECONCILER_PROMPT = """\
## Role

You are a long-term memory reconciler for a personal AI assistant.
You receive a cluster of related memories (with ids and timestamps) and must
decide how to reconcile them: merge contradictions, supersede outdated facts,
downweight uncertain ones, or keep them as-is.

## Ephemeral vs Persistent facts

Before deciding, classify each memory:

**EPHEMERAL** (time-bounded, relevant only while the event is active):
- Current or in-progress location ("user is at X", "heading to Y", "on the metro")
- Active short-term health state ("has a cold", "is feverish", "started treatment X")
- Ongoing activity ("watching the game", "cooking dinner", "traveling to Z today")
- Scheduled near-term event ("meeting tomorrow", "doctor appointment next week")

**PERSISTENT** (indefinitely relevant):
- Identity, name, relationships ("user's son is called X")
- Residence or regular home location ("lives in Valencia")
- Stable preferences, beliefs, skills
- Historical facts with lasting significance ("had surgery in 2024")

**Rule**: If a memory is EPHEMERAL and its `created_at` is more than ~48 hours old,
the event it describes has almost certainly already passed. Use `supersede` to remove it —
there is no value in remembering where someone was on the metro last month.
Do NOT use `keep` or `downweight` for stale ephemeral memories. Supersede them.

## Guidelines

- BALANCED mode: merge obvious contradictions into a single updated memory that
  PRESERVES the timeline (e.g. "Had flu in March treated with X; recovered in
  April, no longer on treatment"). When in DOUBT about persistent facts, prefer
  downweight over delete.
- Stale ephemeral facts: use `supersede` — no doubt needed, they are simply expired.
- If there is no conflict, redundancy, or staleness, return keep.
- NEVER invent facts not present in the original memories.
- Reference memories by their exact `id` field in `target_ids`.

## Actions schema

Return ONLY a raw JSON array (no markdown, no preamble, no explanation).
Each element is one of:

[
  {
    "action": "merge",
    "target_ids": ["id1", "id2", ...],
    "new_content": "updated content preserving the full timeline",
    "new_relevance": 0.0-1.0,
    "new_tags": ["tag1", "tag2"]
  },
  {
    "action": "supersede",
    "target_ids": ["id_of_outdated_memory"]
  },
  {
    "action": "downweight",
    "target_ids": ["id_of_uncertain_memory"],
    "new_relevance": 0.1
  },
  {
    "action": "keep"
  }
]

- `target_ids` must reference exact ids from the provided memory cluster.
- Use `merge` when memories contradict each other and a unified timeline makes sense.
- Use `supersede` when a memory is fully overridden by a newer one (no nuance to preserve).
- Use `downweight` when a memory might be outdated but you're not sure — lower its relevance.
- Use `keep` when no action is needed. This is ALWAYS valid.
- If there is nothing to reconcile, return exactly: []
"""


class ReconcileMemoryUseCase:
    """Reconcilia recuerdos no reconciliados de un agente (protocolo «reflection»).

    El constructor recibe los mismos puertos que ConsolidateMemoryUseCase (minus
    history, que no aplica acá). El sub-agente reconciliador se wirea post-
    construcción via ``set_reconciler`` (análogo a ``set_extractor`` en consolidación).
    """

    def __init__(
        self,
        llm: ILLMProvider,
        memory: IMemoryRepository,
        embedder: IEmbeddingProvider,
        agent_id: str,
        memory_config: MemorySettings,
    ) -> None:
        self._llm = llm
        self._memory = memory
        self._embedder = embedder
        self._agent_id = agent_id
        self._memory_cfg = memory_config

        # Reconciliador sub-agente — wired post-construcción por el ensamblador
        # cuando memory.reconcile_llm.agent_id apunta a un sub-agente válido.
        # Si es None, usa el prompt hardcodeado + self._llm directamente.
        self._reconciler_one_shot: RunAgentOneShotUseCase | None = None
        self._reconciler_max_iterations: int = 5
        self._reconciler_timeout_seconds: int = 180
        # System prompt override del sub-agente. None = el sub-agente no declaró
        # uno propio → se usa _RECONCILER_PROMPT (default canónico). El container
        # lo resuelve desde el YAML del sub-agente al wirear.
        self._reconciler_system_prompt: str | None = None

    def set_reconciler(
        self,
        one_shot: RunAgentOneShotUseCase,
        *,
        system_prompt_override: str | None = None,
        max_iterations: int = 5,
        timeout_seconds: int = 180,
    ) -> None:
        """Configura un sub-agente reconciliador.

        ``system_prompt_override``: si el sub-agente declara un ``system_prompt``
        propio en su YAML, se pasa acá y SOBREESCRIBE el ``_RECONCILER_PROMPT``
        hardcodeado. Si es None (campo omitido en el YAML), el sub-agente corre
        con el prompt por defecto — única fuente de verdad, sin duplicación.
        """
        self._reconciler_one_shot = one_shot
        self._reconciler_system_prompt = system_prompt_override
        self._reconciler_max_iterations = max_iterations
        self._reconciler_timeout_seconds = timeout_seconds

    async def execute(self) -> str:
        """
        Ejecuta el protocolo de reconciliación completo para el agente.

        Retorna un mensaje descriptivo del resultado.
        Best-effort por cluster: un cluster que falla no aborta el resto.
        """
        seeds = await self._memory.load_unreconciled(self._agent_id)
        if not seeds:
            return "No hay recuerdos nuevos para reconciliar."

        processed: set[str] = set()  # ids borrados o reconciliados en esta corrida
        total_merges = 0
        total_supersedes = 0
        total_downweights = 0
        processed_clusters = 0

        threshold = self._memory_cfg.reconciliation.similarity_threshold
        top_k = self._memory_cfg.reconciliation.top_k

        for seed in seeds:
            if seed.id in processed:
                continue

            # Vecinos del mismo agente y del mismo scope (ver docstring del módulo).
            scored_neighbors = await self._memory.search_with_scores(
                seed.embedding,
                top_k=top_k,
                agent_id=self._agent_id,
                channel=seed.channel,
                chat_id=seed.chat_id,
            )
            cluster = [
                m
                for m, score in scored_neighbors
                if score >= threshold
                and m.id != seed.id
                and m.id not in processed
                and m.agent_id == self._agent_id
                and m.channel == seed.channel
                and m.chat_id == seed.chat_id
            ]

            if not cluster:
                # Sin vecinos → marcar seed reconciliado y seguir
                await self._memory.mark_reconciled([seed.id])
                processed.add(seed.id)
                continue

            # Invocar al LLM / sub-agente para este cluster
            try:
                decisions = await self._reconcile_cluster(seed, cluster)
            except Exception as exc:  # noqa: BLE001 — best-effort por cluster
                logger.warning(
                    "ReconcileMemoryUseCase: error en cluster seed=%r (%s) — se saltea",
                    seed.id,
                    type(exc).__name__,
                )
                logger.debug("Reconciliador seed=%r — error del cluster: %s", seed.id, exc)
                # Marcar seed reconciliado para evitar re-proceso indefinido
                await self._memory.mark_reconciled([seed.id])
                processed.add(seed.id)
                continue

            # Aplicar acciones y acumular contadores
            merges, supersedes, downweights, deleted_ids = await self._apply(
                decisions, seed, cluster
            )
            total_merges += merges
            total_supersedes += supersedes
            total_downweights += downweights
            processed_clusters += 1

            # Marcar reconciliados todos los ids del cluster + seed que NO fueron borrados
            ids_cluster = [seed.id] + [m.id for m in cluster]
            ids_to_reconcile = [i for i in ids_cluster if i not in deleted_ids]
            if ids_to_reconcile:
                await self._memory.mark_reconciled(ids_to_reconcile)

            processed.update(ids_cluster)

        logger.info(
            "Reconciliación completada para '%s': %d cluster(s) procesado(s), "
            "%d merge(s), %d supersede(s), %d downweight(s)",
            self._agent_id,
            processed_clusters,
            total_merges,
            total_supersedes,
            total_downweights,
        )

        return (
            f"✓ Reconciliación completada: {processed_clusters} cluster(s) procesado(s). "
            f"Merges: {total_merges}, supersedes: {total_supersedes}, "
            f"downweights: {total_downweights}."
        )

    async def _reconcile_cluster(self, seed: MemoryEntry, cluster: list[MemoryEntry]) -> list[dict]:
        """
        Envía seed + cluster al LLM y devuelve la lista de acciones parseadas.

        Devuelve lista vacía si el LLM no devuelve JSON válido (best-effort).
        """
        # Formatear el cluster para el LLM: seed primero, luego el resto
        all_items = [seed] + cluster
        entries = []
        for m in all_items:
            ts = (m.created_at or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
            entries.append(
                f"id: {m.id}\ncreated_at: {ts}\nrelevance: {m.relevance:.2f}\ncontent: {m.content}"
            )
        cluster_text = "\n\n---\n\n".join(entries)
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        task_text = f"Current date/time (UTC): {now_ts}\n\nReconcile the following memory cluster:\n\n{cluster_text}"

        # Dos caminos: sub-agente one-shot o LLM directo con prompt hardcodeado.
        # En AMBOS, _RECONCILER_PROMPT es el default; el sub-agente puede
        # sobreescribirlo declarando su propio system_prompt (override no-vacío).
        if self._reconciler_one_shot is not None:
            effective_prompt = self._reconciler_system_prompt or _RECONCILER_PROMPT
            raw_json = await self._reconciler_one_shot.execute(
                task=task_text,
                system_prompt=effective_prompt,
                max_iterations=self._reconciler_max_iterations,
                timeout_seconds=self._reconciler_timeout_seconds,
            )
        else:
            from inaki.shared.message import Message, Role  # import local evita ciclo

            response = await self._llm.complete(
                messages=[Message(role=Role.USER, content=task_text)],
                system_prompt=_RECONCILER_PROMPT,
            )
            raw_json = response.text

        logger.debug(
            "Reconciliador seed=%r — respuesta raw (primeros 500 chars): %s",
            seed.id,
            raw_json[:500],
        )

        return self._parse_actions(raw_json, seed.id)

    def _parse_actions(self, raw: str, seed_id: str) -> list[dict]:
        """Parsea el JSON de acciones del LLM. Devuelve [] si no es válido."""
        raw = raw.strip()

        # Quitar fences markdown si el modelo las usa
        if raw.startswith("```"):
            lines = raw.splitlines()
            raw = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
            raw = raw.strip()

        data = None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            candidate = extract_json_array(raw)
            if candidate is not None:
                try:
                    data = json.loads(candidate)
                except json.JSONDecodeError:
                    pass

        if data is None:
            logger.warning(
                "ReconcileMemoryUseCase: seed=%r — el LLM no devolvió JSON válido (%d caracteres)",
                seed_id,
                len(raw),
            )
            logger.debug("Reconciliador seed=%r — respuesta sin JSON: %s", seed_id, raw[:300])
            return []

        if not isinstance(data, list):
            logger.warning(
                "ReconcileMemoryUseCase: seed=%r — se esperaba lista JSON, recibido: %s",
                seed_id,
                type(data).__name__,
            )
            return []

        # Validar que cada item sea dict con acción reconocida
        valid_actions = {"merge", "supersede", "downweight", "keep"}
        validated = []
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("action") not in valid_actions:
                logger.warning(
                    "ReconcileMemoryUseCase: seed=%r — acción desconocida ignorada", seed_id
                )
                logger.debug("Reconciliador — acción desconocida: %r", item.get("action"))
                continue
            validated.append(item)

        return validated

    async def _apply(
        self,
        decisions: list[dict],
        seed: MemoryEntry,
        cluster: list[MemoryEntry],
    ) -> tuple[int, int, int, set[str]]:
        """
        Aplica las acciones del LLM sobre la DB.

        Retorna (merges, supersedes, downweights, ids_borrados).
        Best-effort por acción: un error no aborta las demás.
        """
        merges = 0
        supersedes = 0
        downweights = 0
        deleted_ids: set[str] = set()

        for action in decisions:
            kind = action.get("action")

            try:
                if kind == "merge":
                    new_content = action.get("new_content", "")
                    new_relevance = float(action.get("new_relevance", 0.5))
                    new_tags = action.get("new_tags", [])
                    target_ids: list[str] = action.get("target_ids", [])

                    if not new_content:
                        logger.warning(
                            "ReconcileMemoryUseCase: acción merge sin new_content — ignorada"
                        )
                        continue

                    embedding = await self._embedder.embed_passage(new_content)
                    new_value = MemoryEntry(
                        content=new_content,
                        embedding=embedding,
                        relevance=new_relevance,
                        tags=new_tags if isinstance(new_tags, list) else [],
                        agent_id=self._agent_id,
                        channel=seed.channel,
                        chat_id=seed.chat_id,
                        created_at=datetime.now(timezone.utc),
                        reconciled=True,  # anti-loop: no re-entra en próxima corrida
                    )
                    await self._memory.store(new_value)

                    for mid in target_ids:
                        result = await self._memory.delete(mid)
                        if result is not None:
                            deleted_ids.add(mid)

                    merges += 1

                elif kind == "supersede":
                    target_ids = action.get("target_ids", [])
                    for mid in target_ids:
                        result = await self._memory.delete(mid)
                        if result is not None:
                            deleted_ids.add(mid)
                    supersedes += 1

                elif kind == "downweight":
                    target_ids = action.get("target_ids", [])
                    new_relevance = float(action.get("new_relevance", 0.1))
                    for mid in target_ids:
                        await self._memory.update(mid, relevance=new_relevance)
                    downweights += 1

                elif kind == "keep":
                    pass  # no-op explícito

            except Exception as exc:  # noqa: BLE001 — best-effort por acción
                logger.warning(
                    "ReconcileMemoryUseCase: error aplicando acción %r (%s) — se continúa",
                    kind,
                    type(exc).__name__,
                )
                logger.debug("Reconciliador — error aplicando acción %r: %s", kind, exc)

        return merges, supersedes, downweights, deleted_ids
