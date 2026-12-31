"""ToolRegistry — registro y ejecución de tools."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from typing import Any

from inaki.kernel.domain.tool_privilege import privilege_rejection
from inaki.kernel.ports.embedding_cache_port import IEmbeddingCache
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.kernel.ports.tool_port import ITool, IToolExecutor, ToolResult
from inaki.embedding import resolve_provider_name
from inaki.embedding.similarity import cosine_similarity

logger = logging.getLogger(__name__)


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

    def _register_aliases(self, tool: ITool) -> None:
        self._aliases = {a: name for a, name in self._aliases.items() if name != tool.name}
        for alias in sorted(tool.aliases):
            owner = self._aliases.setdefault(alias, tool.name)
            if owner != tool.name:
                logger.warning(
                    "Tool '%s': el alias '%s' ya es de '%s' — se ignora", tool.name, alias, owner
                )

    def resolve_name(self, tool_name: str) -> str:
        if tool_name in self._tools:
            return tool_name
        return self._aliases.get(tool_name, tool_name)

    def unavailable_names(self) -> frozenset[str]:
        return frozenset(name for name, tool in self._tools.items() if not tool.available())

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def requires_operator(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._tools.get(tool_name)
        if tool is None or not getattr(tool, "requires_operator", False):
            return False
        # `None` (operación ausente) no está en el set: falla cerrado.
        return tool.operation_of(kwargs) not in tool.unlocked_operations

    def leaves_trace(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._tools.get(tool_name)
        # Una tool inexistente no deja rastro: el rechazo de "no encontrada" ya la corta.
        return tool.leaves_trace(kwargs) if tool is not None else False

    def interruptible(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        tool = self._tools.get(tool_name)
        return tool.can_interrupt(kwargs) if tool is not None else False

    def operation_of(self, tool_name: str, kwargs: Mapping[str, Any]) -> str | None:
        tool = self._tools.get(tool_name)
        return tool.operation_of(kwargs) if tool is not None else None

    async def _ensure_embeddings(self) -> None:
        if self._embeddings_ready:
            return
        for tool in self._tools.values():
            if tool.name in self._embeddings:
                continue
            # El texto a embeber combina la descripción (lo que ve el LLM) con los
            # routing_keywords (disparadores multilingües solo para el retrieval).
            # Si routing_keywords está vacío, el texto es solo la descripción → 100%
            # backward-compat con tools que no definen keywords.
            routing_keywords = getattr(tool, "routing_keywords", "") or ""
            embed_text = (
                f"{tool.description}\n\n{routing_keywords}".strip()
                if routing_keywords
                else tool.description
            )
            # El hash incluye el texto combinado: si cambian description O keywords,
            # el cache se invalida y se recalcula el embedding.
            content_hash = hashlib.md5(embed_text.encode("utf-8")).hexdigest()

            embedding: list[float] | None = None
            if self._cache is not None:
                embedding = await self._cache.get(
                    content_hash, self._provider_name, self._dimension
                )

            if embedding is None:
                embedding = await self._embedder.embed_passage(embed_text)
                if self._cache is not None:
                    await self._cache.put(
                        content_hash, self._provider_name, self._dimension, embedding
                    )

            self._embeddings[tool.name] = embedding
        self._embeddings_ready = True
        logger.debug("Embeddings de tools generados: %d tools", len(self._embeddings))

    async def execute(
        self, tool_name: str, args: Mapping[str, Any], *, operator: bool
    ) -> ToolResult:
        kwargs = dict(args)
        if tool_name not in self._tools:
            return ToolResult(
                tool_name=tool_name,
                output=f"Tool '{tool_name}' no encontrada. Tools disponibles: {', '.join(self._tools.keys())}",
                success=False,
                error=f"Tool no registrada: {tool_name}",
                retryable=False,
            )
        tool = self._tools[tool_name]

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
        return [self._schema_dict(tool) for tool in self._tools.values()]

    async def _rank_tools_by_query(
        self,
        query_embedding: list[float],
        top_k: int,
        min_score: float,
    ) -> list[tuple[str, float]]:
        await self._ensure_embeddings()
        if not self._embeddings:
            return []

        scored = [
            (name, cosine_similarity(query_embedding, emb))
            for name, emb in self._embeddings.items()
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
            tool = self._tools.get(name)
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
        return [self._schema_dict(tool) for tool in self._tools.values() if tool.name in top_names]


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
