"""
MemoryTool — tool única de memoria a largo plazo expuesta al LLM.

Reemplaza a la tríada ``search_memory``/``delete_memory``/``update_memory``
(retiradas en la fase 4 del plan `memory-tool-unificada`)
con una sola tool ``memory`` de discriminador ``operation``, misma convención
que ``scheduler`` y ``knowledge_admin``.

Operaciones:
  - ``search``: búsqueda semántica sobre los recuerdos del agente en el SCOPE
    ACTUAL del turno (la persona o el grupo de la conversación).
  - ``list``: los recuerdos más recientes del SCOPE ACTUAL — lo mismo que ve el
    digest, pero con ids (para poder pedir un ``update``/``delete`` sin buscar
    antes).
  - ``search_all`` / ``list_all``: lo mismo sobre TODOS los scopes del agente.
    Solo el operador: la tool es ``requires_operator`` y desbloquea todo lo
    demás en ``unlocked_operations``; el kernel lo hace cumplir.
  - ``update`` / ``delete``: gestión de un recuerdo existente por id, solo si es
    de este agente (un id de otro agente o sin dueño se rechaza). No exigen el
    scope del turno: así el operador actúa sobre lo que encontró con
    ``search_all``. Regeneran el digest del scope de la entry afectada.
  - ``create`` (SOLO si ``capture.enabled``): captura en vivo. Un solo
    ``embed_passage`` sirve para dedup (``search_with_scores`` contra ese
    mismo vector, filtrado por el agente y el scope del turno) y para
    persistir. Si el vecino más cercano supera ``capture.dedup_similarity``
    se fusiona (``update`` del vecino); si no, se crea una entry nueva. Nunca
    en silencio: la salida siempre dice si creó o fusionó, y con qué id.
    Regenera el digest del scope al final.

Scope del turno: ``get_identity()`` (callable inyectado por el composition
root, ver ``_TurnContext.get_identity``). Con identidad del turno
(``("user", slug)`` para un usuario vinculado) es esa: la MISMA clave con la
que el turno lee el digest, así que lo que la tool escribe es lo que el turno
siguiente lee (CI-10) y coincide con el scope de la consolidación nocturna.
Sin identidad, el criterio de siempre: con ``ChannelContext``, su conversación
``(channel_type, chat_id or "")``; sin él (scheduler, ``[bg-N]``, tests),
``None`` → ``channel = None``, ``chat_id = None``: escribe el recuerdo "global"
y lee todo el agente, sin filtro de scope.

Invariante ``outbound-send-single-owner``: esta tool NUNCA escribe en
``history.db`` ni recibe el history store — el tool loop persiste el rastro
protocolar, no la tool.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from inaki.kernel.domain.agent_settings import CaptureSettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.memory.policy import MEMORY_POLICY
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


_DEFAULT_TOP_K = 5
_DEFAULT_LIST_TOP_K = 10
_MAX_TOP_K = 20
_DEFAULT_CREATE_RELEVANCE = 0.8
# Vecinos a traer para el dedup de `create`: la búsqueda ya viene filtrada por
# agente y scope, así que el primero es el candidato; el margen cubre empates.
_DEDUP_TOP_K = 5

# Operaciones siempre disponibles (gestionan datos existentes; inofensivas
# con la DB vacía). `create` se agrega al enum/schema solo si capture.enabled.
_BASE_OPERATIONS = ("search", "list", "update", "delete")

# Leen TODOS los scopes del agente (los recuerdos de todas las personas y grupos):
# solo el operador. La tool lo DECLARA (`requires_operator` + `unlocked_operations`
# sin ellas) y el kernel lo hace cumplir; la tool nunca decide quién es operador.
_ALL_SCOPE_OPERATIONS = ("search_all", "list_all")


def _format_entry_summary(
    *,
    memory_id: str,
    content: str,
    relevance: float,
    tags: list[str],
    created_at: str,
    channel: str | None,
    chat_id: str | None,
    score: float | None = None,
) -> str:
    """Línea compacta para el output textual del LLM."""
    score_part = f" score={score:.3f}" if score is not None else ""
    scope_part = f" scope=({channel or '-'}, {chat_id or '-'})"
    tags_part = f" tags={tags}" if tags else ""
    return (
        f"id={memory_id} relevance={relevance:.2f}{score_part}{scope_part}"
        f" created_at={created_at}{tags_part}\n  content: {content}"
    )


class MemoryTool(ITool):
    name = "memory"
    # `description` se arma dinámicamente en __init__ porque depende de si
    # `capture.enabled` habilita la operación `create` — ver _build_description.
    description = ""
    routing_keywords = (
        # search/list (recall) — de la tool search_memory original.
        "te acordás, qué te dije sobre, qué guardé, qué recordás de mí, mis datos, "
        "lo que hablamos, qué sabés sobre mí, mis preferencias, recordá lo que. "
        "do you remember, what did I tell you about, what do you know about me, "
        "my preferences, what we discussed, recall about me. "
        "tu te souviens, qu'est-ce que je t'ai dit, mes préférences, ce qu'on a dit. "
        # create/update/delete (captura y edición) — nuevos, multilingües es/en/fr.
        "acordate de esto, recordá que, guardá esto, guardate este dato, "
        "olvidate de, borrá ese recuerdo, borrá esa memoria, corregí el recuerdo, "
        "actualizá ese recuerdo. "
        "remember that, save this, keep in mind that, forget that, delete that memory, "
        "correct that memory, update that memory. "
        "souviens-toi que, retiens que, oublie ça, supprime ce souvenir, corrige ce souvenir."
    )

    def __init__(
        self,
        *,
        memory: IMemoryRepository,
        embedder: IEmbeddingProvider,
        agent_id: str,
        get_identity: Callable[[], IdentityScope | None],
        digest: DigestWriter,
        capture: CaptureSettings,
    ) -> None:
        self._memory = memory
        self._embedder = embedder
        self._agent_id = agent_id
        self._get_identity = get_identity
        self._digest = digest
        self._capture = capture

        operations = list(_BASE_OPERATIONS)
        if capture.enabled:
            operations.append("create")
        # Todo lo de un scope es libre; leer todos los scopes es del operador.
        self.requires_operator = True
        self.unlocked_operations = frozenset(operations)
        operations.extend(_ALL_SCOPE_OPERATIONS)
        self._valid_operations = tuple(operations)
        # Escribir memoria deja rastro fuera de la conversación: en un turno efímero
        # el kernel lo rechaza (la lectura sigue libre). Solo se nombran operaciones
        # del enum: sin `capture`, `create` no existe.
        self.operation_param = "operation"
        self.trace_operations = frozenset(
            op for op in ("create", "update", "delete") if op in self._valid_operations
        )

        self.description = _build_description(capture.enabled)
        self.parameters_schema = _build_parameters_schema(self._valid_operations)

    # -- scope del turno ----------------------------------------------------

    def _scope_actual(self) -> tuple[str | None, str | None]:
        """Resuelve ``(channel, chat_id)`` del scope que da ``get_identity()``.

        ``None`` (sin identidad ni contexto: scheduler, ``[bg-N]``, tests) →
        ``(None, None)``, el recuerdo "global".
        """
        identity = self._get_identity()
        if identity is None:
            return None, None
        return identity.channel, identity.chat_id

    # -- despacho -------------------------------------------------------

    async def execute(self, **kwargs) -> ToolResult:
        # Misma función que la autorización del kernel: despacho y privilegio no
        # pueden divergir.
        operation = self.operation_of(kwargs) or ""

        # `create` con capture apagado tiene un mensaje PROPIO que nombra el
        # flag — no el genérico "unknown operation" (que además ni siquiera
        # listaría 'create' entre las válidas). Chequeo explícito ANTES del
        # despacho por tabla para no perder esa distinción.
        if operation == "create" and not self._capture.enabled:
            return self._fail(
                "Operation 'create' is disabled: set 'memories.capture.enabled: true' "
                "in the agent config to enable live memory capture."
            )

        if operation not in self._valid_operations:
            return self._fail(
                f"Unknown operation '{operation}'. Valid operations: "
                f"{', '.join(self._valid_operations)}."
            )

        try:
            if operation == "search":
                return await self._search(kwargs, all_scopes=False)
            if operation == "search_all":
                return await self._search(kwargs, all_scopes=True)
            if operation == "list":
                return await self._list(kwargs, all_scopes=False)
            if operation == "list_all":
                return await self._list(kwargs, all_scopes=True)
            if operation == "update":
                return await self._update(kwargs)
            if operation == "delete":
                return await self._delete(kwargs)
            return await self._create(kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.exception("MemoryTool: error inesperado (operation=%s)", operation)
            # Excepción no prevista del repo/embedder — típicamente transitoria
            # (lock de DB, timeout de red). retryable=True, igual que las tools
            # viejas: un `except Exception` acá no es un error de validación de
            # parámetros (esos usan `_fail(..., retryable=False)` explícito más
            # arriba), y contarlo como no-retryable dispara antes el circuit
            # breaker del tool loop (`inaki/kernel/_tool_loop.py`).
            return self._fail(f"Internal error: {exc}", retryable=True)

    def _fail(self, message: str, *, retryable: bool = False) -> ToolResult:
        return ToolResult(
            tool_name=self.name,
            output=message,
            success=False,
            error=message,
            retryable=retryable,
        )

    def _ok(self, output: str) -> ToolResult:
        return ToolResult(tool_name=self.name, output=output, success=True)

    # -- search ---------------------------------------------------------

    def _read_scope(self, *, all_scopes: bool) -> tuple[str | None, str | None]:
        """Scope de lectura: el del turno, o ninguno (todo el agente) en ``*_all``."""
        return (None, None) if all_scopes else self._scope_actual()

    async def _search(self, kwargs: dict, *, all_scopes: bool) -> ToolResult:
        operation = "search_all" if all_scopes else "search"
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return self._fail(f"The 'query' parameter is required for operation '{operation}'.")

        top_k = _clamp_top_k(kwargs.get("top_k"), default=_DEFAULT_TOP_K)
        channel, chat_id = self._read_scope(all_scopes=all_scopes)

        query_vec = await self._embedder.embed_query(query)
        scored = await self._memory.search_with_scores(
            query_vec, top_k=top_k, agent_id=self._agent_id, channel=channel, chat_id=chat_id
        )

        if not scored:
            return self._ok("No memories matched that query.")

        lines = [f"Found {len(scored)} memory entries:"]
        for entry, score in scored:
            lines.append(
                _format_entry_summary(
                    memory_id=entry.id,
                    content=entry.content,
                    relevance=entry.relevance,
                    tags=entry.tags,
                    created_at=entry.created_at.isoformat(),
                    channel=entry.channel,
                    chat_id=entry.chat_id,
                    score=score,
                )
            )
        return self._ok("\n".join(lines))

    # -- list -------------------------------------------------------------

    async def _list(self, kwargs: dict, *, all_scopes: bool) -> ToolResult:
        top_k = _clamp_top_k(kwargs.get("top_k"), default=_DEFAULT_LIST_TOP_K)
        channel, chat_id = self._read_scope(all_scopes=all_scopes)

        entries = await self._memory.get_recent(
            top_k,
            agent_id=self._agent_id,
            channel=channel,
            chat_id=chat_id,
        )

        if not entries:
            return self._ok("No memories recorded for this scope yet.")

        lines = [f"{len(entries)} memory entries for this scope:"]
        for entry in entries:
            lines.append(
                _format_entry_summary(
                    memory_id=entry.id,
                    content=entry.content,
                    relevance=entry.relevance,
                    tags=entry.tags,
                    created_at=entry.created_at.isoformat(),
                    channel=entry.channel,
                    chat_id=entry.chat_id,
                )
            )
        return self._ok("\n".join(lines))

    # -- update -------------------------------------------------------------

    async def _update(self, kwargs: dict) -> ToolResult:
        memory_id = str(kwargs.get("memory_id") or "").strip()
        if not memory_id:
            return self._fail("The 'memory_id' parameter is required for operation 'update'.")

        content_raw = kwargs.get("content")
        tags_raw = kwargs.get("tags")
        relevance_raw = kwargs.get("relevance")

        if content_raw is None and tags_raw is None and relevance_raw is None:
            return self._fail(
                "At least one of 'content', 'tags' or 'relevance' must be provided "
                "for operation 'update'."
            )

        content: str | None = None
        if content_raw is not None:
            content = str(content_raw).strip()
            if not content:
                return self._fail("'content' cannot be empty.")

        tags: list[str] | None = None
        if tags_raw is not None:
            if not isinstance(tags_raw, list):
                return self._fail("'tags' must be a list of strings.")
            tags = [str(t) for t in tags_raw]

        relevance: float | None = None
        if relevance_raw is not None:
            try:
                relevance = float(relevance_raw)
            except (TypeError, ValueError):
                return self._fail("'relevance' must be a number between 0.0 and 1.0.")
            if not (0.0 <= relevance <= 1.0):
                return self._fail("'relevance' must be between 0.0 and 1.0.")

        refused = await self._refuse_foreign(memory_id, "update")
        if refused is not None:
            return refused

        embedding: list[float] | None = None
        if content is not None:
            embedding = await self._embedder.embed_passage(content)

        entry = await self._memory.update(
            memory_id,
            content=content,
            tags=tags,
            relevance=relevance,
            embedding=embedding,
        )

        if entry is None:
            return self._fail(
                f"No active memory with id '{memory_id}' (deleted or never existed). "
                "Update aborted."
            )

        await self._digest.write(entry.channel, entry.chat_id)

        return self._ok(
            f"Updated memory id={entry.id}\n"
            f"  content: {entry.content}\n"
            f"  relevance: {entry.relevance:.2f}\n"
            f"  tags: {json.dumps(entry.tags, ensure_ascii=False)}\n"
            f"  scope: ({entry.channel or '-'}, {entry.chat_id or '-'})"
        )

    async def _refuse_foreign(self, memory_id: str, operation: str) -> ToolResult | None:
        """Rechaza un id que no es de este agente (otro agente o sin dueño).

        El fichero de memoria es compartido entre agentes: un id ajeno nunca se
        edita ni se borra desde acá. Un id que no existe sigue su camino (el
        mensaje de "not found" de cada operación).
        """
        existing = await self._memory.get_by_id(memory_id)
        if existing is None or existing.agent_id == self._agent_id:
            return None
        return self._fail(
            f"Memory id '{memory_id}' belongs to another agent: this agent cannot {operation} it."
        )

    # -- delete -------------------------------------------------------------

    async def _delete(self, kwargs: dict) -> ToolResult:
        memory_id = str(kwargs.get("memory_id") or "").strip()
        if not memory_id:
            return self._fail("The 'memory_id' parameter is required for operation 'delete'.")

        refused = await self._refuse_foreign(memory_id, "delete")
        if refused is not None:
            return refused

        entry = await self._memory.delete(memory_id)

        if entry is None:
            existing = await self._memory.get_by_id(memory_id)
            if existing is None:
                return self._fail(
                    f"Memory id '{memory_id}' not found in database. Make sure to call "
                    "operation='search' or operation='list' first and use the exact UUID "
                    "from those results — never invent or reuse IDs from other sources."
                )
            return self._ok(f"Memory id '{memory_id}' was already deleted. No-op.")

        await self._digest.write(entry.channel, entry.chat_id)

        return self._ok(
            f"Deleted memory id={entry.id}\n"
            f"  content: {entry.content}\n"
            f"  scope: ({entry.channel or '-'}, {entry.chat_id or '-'})"
        )

    # -- create ---------------------------------------------------------

    async def _create(self, kwargs: dict) -> ToolResult:
        content = str(kwargs.get("content") or "").strip()
        if not content:
            return self._fail("The 'content' parameter is required for operation 'create'.")

        tags_raw = kwargs.get("tags")
        if tags_raw is None:
            tags: list[str] = []
        elif isinstance(tags_raw, list):
            tags = [str(t) for t in tags_raw]
        else:
            return self._fail("'tags' must be a list of strings.")

        relevance_raw = kwargs.get("relevance")
        if relevance_raw is None:
            relevance = _DEFAULT_CREATE_RELEVANCE
        else:
            try:
                relevance = float(relevance_raw)
            except (TypeError, ValueError):
                return self._fail("'relevance' must be a number between 0.0 and 1.0.")
        if not (0.0 <= relevance <= 1.0):
            return self._fail("'relevance' must be between 0.0 and 1.0.")

        channel, chat_id = self._scope_actual()

        # Una sola llamada al embedder: sirve para el dedup (search_with_scores)
        # Y para persistir (store/update), sea cual sea el desenlace.
        embedding = await self._embedder.embed_passage(content)

        # El store es COMPARTIDO por todos los agentes (aislamiento por columna,
        # no por fichero): la búsqueda se filtra por el agente propio y por el
        # scope del turno, así un `create` nunca fusiona contra la memoria de
        # otro agente ni contra la de otra persona o grupo. El chequeo de
        # `agent_id` de abajo queda como defensa: un recuerdo sin dueño
        # (`agent_id=None`) NUNCA es candidato a fusión.
        neighbors = await self._memory.search_with_scores(
            embedding,
            top_k=_DEDUP_TOP_K,
            agent_id=self._agent_id,
            channel=channel,
            chat_id=chat_id,
        )
        candidate = next(
            ((entry, score) for entry, score in neighbors if entry.agent_id == self._agent_id),
            None,
        )
        if candidate is not None:
            neighbor, score = candidate
            if score >= self._capture.dedup_similarity:
                merged_tags = list(neighbor.tags)
                for t in tags:
                    if t not in merged_tags:
                        merged_tags.append(t)
                merged_relevance = max(neighbor.relevance, relevance)

                updated = await self._memory.update(
                    neighbor.id,
                    content=content,
                    tags=merged_tags,
                    relevance=merged_relevance,
                    embedding=embedding,
                )
                if updated is None:
                    # `neighbor` venía de search_with_scores (activo, no
                    # deleted): esto solo pasa ante una carrera externa (otro
                    # caller borró el recuerdo entre el search y el update).
                    return self._fail(
                        f"Dedup target id={neighbor.id} was deleted concurrently; "
                        "retry the create.",
                        retryable=True,
                    )
                await self._digest.write(updated.channel, updated.chat_id)
                return self._ok(
                    f"Merged into existing memory id={updated.id} (similarity={score:.3f})\n"
                    f"  previous: {neighbor.content}\n"
                    f"  now: {updated.content}\n"
                    f"  scope: ({updated.channel or '-'}, {updated.chat_id or '-'})"
                )

        entry = MemoryEntry(
            content=content,
            embedding=embedding,
            relevance=relevance,
            tags=tags,
            agent_id=self._agent_id,
            channel=channel,
            chat_id=chat_id,
        )
        await self._memory.store(entry)
        await self._digest.write(channel, chat_id)

        return self._ok(
            f"Created memory id={entry.id} scope=({channel or '-'}, {chat_id or '-'})\n"
            f"  content: {entry.content}"
        )


def _clamp_top_k(raw: Any, *, default: int) -> int:
    top_k = int(raw) if raw is not None else default
    return max(1, min(top_k, _MAX_TOP_K))


def _build_description(capture_enabled: bool) -> str:
    base = (
        "Manage the user's long-term memory for this agent — distilled facts, "
        "preferences, and events about the user, separate from raw conversation "
        "history. Operations: search, list, update, delete"
        + (", create" if capture_enabled else "")
        + ", search_all, list_all. "
        "Use 'search' to find memories by semantic similarity (needs 'query') and "
        "'list' to see the most recent ones (no query needed — this is what the "
        "digest shows you). Both read ONLY the memories of the CURRENT conversation "
        "(this person, or this group). "
        "'search_all' and 'list_all' do the same across EVERY person and group this "
        "agent remembers; they are reserved to the operator and only make sense when "
        "the operator explicitly asks about other people's memories — never use them "
        "on your own initiative. "
        "All of them return each entry's real UUID 'id' — you need it for 'update' "
        "and 'delete'. Never invent or guess a UUID. "
        "Use 'update' to edit an existing memory's content, tags, or relevance "
        "(needs 'memory_id' and at least one field to change). "
        "Use 'delete' to soft-delete a memory by its 'memory_id'. "
    )
    if capture_enabled:
        base += (
            "Use 'create' to save a new memory in your own words as soon as the "
            "conversation reveals something worth remembering long-term (needs "
            "'content'; optional 'tags' and 'relevance', default 0.8). Apply this "
            "policy when deciding what to save:\n\n"
            f"{MEMORY_POLICY}\n"
            "'create' automatically deduplicates: if the new content is very "
            "similar to an existing memory, it MERGES into that memory instead of "
            "creating a duplicate — the result tells you whether it created a new "
            "entry or merged into an existing one, and with which id. "
        )
    base += (
        "This tool is for DISTILLED facts about the user, not verbatim text — for "
        "the literal text of a past conversation use `search_history`, and for "
        "documents or knowledge bases use `knowledge_search`."
    )
    return base


def _build_parameters_schema(valid_operations: tuple[str, ...]) -> dict:
    return {
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": list(valid_operations),
                "description": "Operation to perform.",
            },
            "query": {
                "type": "string",
                "description": "Semantic search query (required for 'search' and 'search_all').",
            },
            "top_k": {
                "type": "integer",
                "description": (
                    "Maximum number of results for 'search'/'search_all' (default 5) "
                    "or 'list'/'list_all' (default 10). Capped at 20."
                ),
            },
            "memory_id": {
                "type": "string",
                "description": (
                    "UUID of the memory entry to act on (required for 'update' and "
                    "'delete'). Obtain it from a previous search or list result — "
                    "never invent one."
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "For 'create': the memory text to save (required). For 'update': "
                    "new content that replaces the existing one and triggers embedding "
                    "recomputation (optional)."
                ),
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "For 'create': optional tags for the new memory. For 'update': "
                    "replaces the existing tags list."
                ),
            },
            "relevance": {
                "type": "number",
                "description": (
                    "Confidence (0.0-1.0) that this memory is worth keeping. For "
                    "'create', optional, default 0.8. For 'update', optional new value."
                ),
            },
        },
        "required": ["operation"],
    }
