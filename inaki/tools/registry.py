"""ToolRegistry — registro y ejecución de tools."""

from __future__ import annotations

import copy
import hashlib
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from inaki.embedding import resolve_provider_name
from inaki.embedding.similarity import cosine_similarity
from inaki.kernel.domain.tool_privilege import privilege_rejection
from inaki.kernel.ports.embedding_cache_port import IEmbeddingCache
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.kernel.ports.tool_port import (
    ITool,
    IToolExecutor,
    ITurnToolSource,
    ToolResult,
    routing_text,
)

logger = logging.getLogger(__name__)

_MAX_TURN_EMBEDDINGS = 500
"""Vectores de tools de turno en memoria. Pasado el tope se sueltan: siguen en la caché."""

_turn_tools: ContextVar[tuple[IToolExecutor, dict[str, ITool]] | None] = ContextVar(
    "turn_tools", default=None
)
"""Las tools del turno en curso y el registro que las abrió. Task-safe: dos turnos a la vez del
mismo agente ven cada uno las suyas, y un turno anidado de OTRO agente no ve las del de afuera."""


class ToolRegistry(IToolExecutor):
    def __init__(
        self,
        embedder: IEmbeddingProvider,
        cache: IEmbeddingCache | None = None,
        dimension: int = 384,
    ) -> None:
        self._tools: dict[str, ITool] = {}
        self._aliases: dict[str, str] = {}
        self._embedder = embedder
        self._cache = cache
        self._dimension = dimension
        self._provider_name = resolve_provider_name(embedder)
        self._embeddings: dict[str, list[float]] = {}
        self._embeddings_ready = False
        self._turn_sources: list[ITurnToolSource] = []
        # Por hash del texto y NO por nombre: dos usuarios pueden declarar distinto la misma.
        self._turn_embeddings: dict[str, list[float]] = {}

    def add_turn_source(self, source: ITurnToolSource) -> None:
        self._turn_sources.append(source)

    @asynccontextmanager
    async def open_turn(self) -> AsyncIterator[None]:
        token = _turn_tools.set((self, await self._collect_turn_tools()))
        try:
            yield
        finally:
            _turn_tools.reset(token)

    async def _collect_turn_tools(self) -> dict[str, ITool]:
        collected: dict[str, ITool] = {}
        for source in self._turn_sources:
            try:
                tools = await source.turn_tools()
            except Exception:
                # El turno vale igual sin ellas: el usuario recibe su respuesta.
                logger.exception("No se pudieron leer las tools del turno")
                continue
            for tool in tools:
                # Las del agente ganan, también por alias: quien declara una tool no puede
                # hacerse pasar por una del servidor.
                if self.reserves(tool.name) or tool.name in collected:
                    logger.warning("Tool de turno '%s': el nombre ya está en uso", tool.name)
                    continue
                collected[tool.name] = tool
        return collected

    def reserves(self, name: str) -> bool:
        """Si ``name`` es de una tool del agente, o un alias suyo."""
        return name in self._tools or name in self._aliases

    def _current(self) -> dict[str, ITool]:
        """Las tools del agente y, dentro de un turno suyo, las de ese turno."""
        opened = _turn_tools.get()
        if opened is None or opened[0] is not self or not opened[1]:
            return self._tools
        return {**self._tools, **opened[1]}  # sin choques: ``_collect_turn_tools`` los descarta

    def register(self, tool: ITool) -> None:
        # Ruidoso y al registrar: una declaración incoherente no puede llegar a ejecutarse.
        _validate_privilege(tool)
        _validate_trace(tool)
        previous = self._tools.get(tool.name)
        if previous is not None and previous.requires_operator:
            # Una extensión (se registran DESPUÉS de los builtins) puede pisar por nombre.
            # Perder el privilegio en silencio es justo lo que las invariantes prohíben.
            if not tool.requires_operator:
                logger.warning(
                    "Tool '%s' pisada por otra que NO declara requires_operator: se pierde "
                    "el privilegio de operador que tenía la anterior",
                    tool.name,
                )
            else:
                unlocked = tool.unlocked_operations - previous.unlocked_operations
                if unlocked:
                    logger.warning(
                        "Tool '%s' pisada por otra que desbloquea operaciones que la anterior "
                        "protegía (%s): se pierde ese privilegio de operador",
                        tool.name,
                        ", ".join(sorted(unlocked)),
                    )
        self._tools[tool.name] = tool
        self._register_aliases(tool)
        self._embeddings_ready = False  # invalidar cache si se registran más tools
        logger.debug("Tool registrada: '%s'", tool.name)

    def with_replaced(self, tools: Iterable[ITool]) -> ToolRegistry:
        """Una vista de este registro con ``tools`` en lugar de las suyas del mismo nombre.

        Para el hijo de una delegación: las mismas tools, fuentes de turno y privilegios que el
        padre, pero con las de ficheros encerradas en su directorio. El padre no cambia. Una
        tool pisada por una extensión (otra clase) se deja: es otra tool y su privilegio es suyo.
        """
        view = copy.copy(self)
        replacements = {t.name: t for t in tools}
        view._tools = {
            name: replacements[name] if type(replacements.get(name)) is type(tool) else tool
            for name, tool in self._tools.items()
        }
        view._embeddings = {}
        view._embeddings_ready = False
        view._turn_embeddings = {}
        return view

    def _register_aliases(self, tool: ITool) -> None:
        self._aliases = {a: name for a, name in self._aliases.items() if name != tool.name}
        for alias in sorted(tool.aliases):
            owner = self._aliases.setdefault(alias, tool.name)
            if owner != tool.name:
                logger.warning(
                    "Tool '%s': el alias '%s' ya es de '%s' — se ignora", tool.name, alias, owner
                )

    def resolve_name(self, tool_name: str) -> str:
        if tool_name in self._current():
            return tool_name
        return self._aliases.get(tool_name, tool_name)

    def unavailable_names(self) -> frozenset[str]:
        return frozenset(name for name, tool in self._current().items() if not tool.available())

    def __contains__(self, name: object) -> bool:
        return name in self._current()

    def requires_operator(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._current().get(tool_name)
        return tool.is_privileged(kwargs) if tool is not None else False

    def spends_user_message(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._current().get(tool_name)
        return tool.spends_user_message(kwargs) if tool is not None else False

    def leaves_trace(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._current().get(tool_name)
        # Una tool inexistente no deja rastro: el rechazo de "no encontrada" ya la corta.
        return tool.leaves_trace(kwargs) if tool is not None else False

    def interruptible(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._current().get(tool_name)
        return tool.can_interrupt(kwargs) if tool is not None else False

    def operation_of(self, tool_name: str, kwargs: Mapping[str, Any]) -> str | None:
        tool = self._current().get(tool_name)
        return tool.operation_of(kwargs) if tool is not None else None

    async def _ensure_embeddings(self) -> None:
        if self._embeddings_ready:
            return
        for tool in self._tools.values():
            if tool.name not in self._embeddings:
                self._embeddings[tool.name] = await self._embed(routing_text(tool))
        self._embeddings_ready = True
        logger.debug("Embeddings de tools generados: %d tools", len(self._embeddings))

    async def _embed(self, text: str) -> list[float]:
        """El vector de ``text``, de la caché si está. El hash es del texto entero: si cambia
        la descripción o las keywords, se recalcula."""
        content_hash = _hash(text)
        if self._cache is not None:
            cached = await self._cache.get(content_hash, self._provider_name, self._dimension)
            if cached is not None:
                return cached
        embedding = await self._embedder.embed_passage(text)
        if self._cache is not None:
            await self._cache.put(content_hash, self._provider_name, self._dimension, embedding)
        return embedding

    async def _embed_for_turn(self, text: str) -> list[float]:
        key = _hash(text)
        embedding = self._turn_embeddings.get(key)
        if embedding is None:
            embedding = await self._embed(text)
            if len(self._turn_embeddings) >= _MAX_TURN_EMBEDDINGS:
                self._turn_embeddings.clear()
            self._turn_embeddings[key] = embedding
        return embedding

    async def warm(self, texts: Iterable[str]) -> None:
        for text in texts:
            await self._embed_for_turn(text)

    async def _current_embeddings(self) -> dict[str, list[float]]:
        await self._ensure_embeddings()
        current = self._current()
        if current is self._tools:
            return self._embeddings
        return {
            **{
                name: await self._embed_for_turn(routing_text(tool))
                for name, tool in current.items()
                if name not in self._tools
            },
            **self._embeddings,
        }

    async def execute(
        self, tool_name: str, args: Mapping[str, Any], *, operator: bool
    ) -> ToolResult:
        kwargs = dict(args)
        current = self._current()
        if tool_name not in current:
            return ToolResult(
                tool_name=tool_name,
                output=f"Tool '{tool_name}' no encontrada. Tools disponibles: {', '.join(current)}",
                success=False,
                error=f"Tool no registrada: {tool_name}",
                retryable=False,
            )
        tool = current[tool_name]

        # Privilegio: la única puerta que ningún caller esquiva (tool loop, slash
        # commands, `/admin/tool/invoke`). Quién es operador lo decide el caller; acá
        # solo se hace cumplir. Va antes de validar argumentos: a un no-operador no se
        # le explica cómo completar una llamada que no puede hacer.
        if not operator and self.requires_operator(tool_name, kwargs):
            operation = tool.operation_of(kwargs)
            rejection = privilege_rejection(tool_name, operation)
            logger.warning(
                "[privilegio] '%s'%s rechazada: caller sin operador",
                tool_name,
                f" (operación '{operation}')" if operation else "",
            )
            return ToolResult(
                tool_name=tool_name,
                output=rejection,
                success=False,
                error=rejection,
                retryable=False,
            )

        # Validar argumentos obligatorios ANTES de invocar. El LLM a veces emite
        # tool calls incompletas (caso real: `delegate` sin `agent_id`). Sin esta
        # guarda, `tool.execute(**kwargs)` revienta con un TypeError críptico
        # ("missing 1 required positional argument: 'agent_id'") que el modelo no
        # sabe interpretar ni corregir. Validamos contra el `required` del schema
        # —el contrato que le advertimos al LLM— y devolvemos un error claro y
        # RETRYABLE para que reintente con los campos que faltan, en vez de
        # tripear el circuit breaker con un fallo que el modelo puede arreglar.
        missing = _missing_required_args(tool, kwargs)
        if missing:
            logger.warning(
                "Tool '%s' invocada sin argumentos obligatorios %s (recibidos: %s)",
                tool_name,
                missing,
                list(kwargs.keys()),
            )
            return ToolResult(
                tool_name=tool_name,
                output=(
                    f"Faltan argumentos obligatorios para '{tool_name}': "
                    f"{', '.join(missing)}. Argumentos esperados: "
                    f"{_format_expected_args(tool)}. Reintentá la llamada "
                    f"incluyendo {', '.join(missing)}."
                ),
                success=False,
                error=f"missing_required_args: {', '.join(missing)}",
                retryable=True,
            )

        try:
            return await tool.execute(**kwargs)
        except Exception as exc:
            logger.exception("Error ejecutando tool '%s'", tool_name)
            return ToolResult(
                tool_name=tool_name,
                output=f"Error interno en '{tool_name}': {exc}",
                success=False,
                error=str(exc),
                retryable=False,
            )

    def _schema_dict(self, tool: ITool) -> dict:
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters_schema,
            },
        }

    def get_schemas(self) -> list[dict]:
        return [self._schema_dict(tool) for tool in self._current().values()]

    async def _rank_tools_by_query(
        self,
        query_embedding: list[float],
        top_k: int,
        min_score: float,
    ) -> list[tuple[str, float]]:
        embeddings = await self._current_embeddings()
        if not embeddings:
            return []

        scored = [
            (name, cosine_similarity(query_embedding, emb)) for name, emb in embeddings.items()
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        if min_score > 0.0:
            scored = [(name, s) for name, s in scored if s >= min_score]
        return scored[:top_k]

    async def get_schemas_relevant_with_scores(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        min_score: float = 0.0,
    ) -> list[tuple[dict, float]]:
        ranked = await self._rank_tools_by_query(query_embedding, top_k, min_score)
        out: list[tuple[dict, float]] = []
        for name, score in ranked:
            tool = self._current().get(name)
            if tool is not None:
                out.append((self._schema_dict(tool), score))
        return out

    async def get_schemas_relevant(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        min_score: float = 0.0,
    ) -> list[dict]:
        ranked = await self._rank_tools_by_query(query_embedding, top_k, min_score)
        top_names = {name for name, _ in ranked}
        return [
            self._schema_dict(tool) for tool in self._current().values() if tool.name in top_names
        ]


def _hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _validate_privilege(tool: ITool) -> None:
    """Rechaza al REGISTRAR una declaración de ``unlocked_operations`` incoherente.

    Una operación desbloqueada que no se puede despachar (o una tool no privilegiada con
    desbloqueos) es un error de quien escribió la tool; fallar acá, con el nombre de la
    tool, evita descubrirlo en un turno.
    """
    unlocked = tool.unlocked_operations
    if not unlocked:
        return
    named = ", ".join(sorted(unlocked))
    if not tool.requires_operator:
        raise ValueError(
            f"Tool '{tool.name}': declara unlocked_operations ({named}) pero "
            "requires_operator es False. Las operaciones desbloqueadas solo tienen sentido "
            "sobre una tool privilegiada."
        )
    param = tool.operation_param
    if param is None:
        raise ValueError(
            f"Tool '{tool.name}': declara unlocked_operations ({named}) pero "
            "operation_param es None. Sin el nombre del parámetro que despacha no hay "
            "operación que desbloquear."
        )
    properties = (tool.parameters_schema or {}).get("properties", {})
    declared = (properties.get(param) or {}).get("enum") or []
    extras = sorted(unlocked - set(declared))
    if extras:
        raise ValueError(
            f"Tool '{tool.name}': unlocked_operations incluye {', '.join(extras)}, que no "
            f"está en el enum del parámetro '{param}' de parameters_schema "
            f"({', '.join(map(str, declared)) or 'sin enum'})."
        )


def _validate_trace(tool: ITool) -> None:
    """Rechaza al REGISTRAR una declaración de ``trace_operations`` incoherente.

    Mismas reglas que ``unlocked_operations``: sin ``operation_param`` no hay operación
    que leer, y una operación fuera del ``enum`` nunca se despacharía.
    """
    with_trace = tool.trace_operations
    if not with_trace:
        return
    named = ", ".join(sorted(with_trace))
    param = tool.operation_param
    if param is None:
        raise ValueError(
            f"Tool '{tool.name}': declara trace_operations ({named}) pero "
            "operation_param es None. Sin el parámetro que despacha no hay operación que leer."
        )
    properties = (tool.parameters_schema or {}).get("properties", {})
    declared = (properties.get(param) or {}).get("enum") or []
    extras = sorted(with_trace - set(declared))
    if extras:
        raise ValueError(
            f"Tool '{tool.name}': trace_operations incluye {', '.join(extras)}, que no "
            f"está en el enum del parámetro '{param}' de parameters_schema "
            f"({', '.join(map(str, declared)) or 'sin enum'})."
        )


def _missing_required_args(tool: ITool, kwargs: dict) -> list[str]:
    """Devuelve los parámetros ``required`` del schema que no están en ``kwargs``.

    Fuente de verdad: ``tool.parameters_schema["required"]`` — el contrato que
    se le expone al LLM. Robusto ante schemas sin ``required`` o malformados.
    """
    schema = getattr(tool, "parameters_schema", None) or {}
    required = schema.get("required", [])
    if not isinstance(required, list):
        return []
    return [name for name in required if name not in kwargs]


def _format_expected_args(tool: ITool) -> str:
    """Formatea los parámetros del schema como ``nombre (obligatorio|opcional)``.

    Le da al LLM el contrato completo de la tool en el mensaje de error, para
    que sepa exactamente qué reenviar.
    """
    schema = getattr(tool, "parameters_schema", None) or {}
    props = schema.get("properties", {})
    if not isinstance(props, dict) or not props:
        return "(sin parámetros declarados)"
    required = set(schema.get("required", []) or [])
    return ", ".join(
        f"{name} ({'obligatorio' if name in required else 'opcional'})" for name in props
    )


def instantiate_tool(tool_cls: type[ITool], *, config_store: IToolConfigStore) -> ITool:
    """Construye una tool respetando el Tool Config Protocol.

    Una clase que declara ``config_namespace`` recibe el store compartido como
    ``config_store``; el resto conserva el contrato de cero argumentos. Es la
    ÚNICA regla de instanciación de tools de terceros (extensiones), para que el
    protocolo viva en un solo sitio y no en cada punto de registro.
    """
    if getattr(tool_cls, "config_namespace", ""):
        return tool_cls(config_store=config_store)  # type: ignore[call-arg]
    return tool_cls()
